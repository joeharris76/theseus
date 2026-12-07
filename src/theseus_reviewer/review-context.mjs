import { createReadStream } from "node:fs";
import { lstat, readdir, realpath } from "node:fs/promises";
import path from "node:path";
import { createInterface } from "node:readline";

const MAX_LINES = 200;
const MAX_BYTES = 32_768;
const rejected = { isError: true, content: [{ type: "text", text: "Not readable in the projected review workspace." }] };
const result = (text, details) => ({ content: [{ type: "text", text }], details });

export default function (pi) {
  const root = process.env.THESEUS_REVIEW_VIEW;
  if (!root || !path.isAbsolute(root)) throw new Error("missing projected review workspace");
  pi.registerTool({
    name: "review_context",
    label: "Read review context",
    description: "List a repository-relative directory ('.' for root), or read up to 200 complete lines of a regular file, with optional 1-based start and end lines.",
    parameters: pi.zod.object({
      path: pi.zod.string(),
      start: pi.zod.number().int().min(1).max(2_147_483_647).optional(),
      end: pi.zod.number().int().min(1).max(2_147_483_647).optional(),
    }),
    approval: "read",
    async execute(_id, args, signal) {
      const name = args.path;
      if (name !== "." && (/[\\:\0]/.test(name) || name.split("/").some(p => !p || p === "." || p === ".." || p.toLowerCase() === ".git"))) return rejected;
      const start = args.start ?? 1;
      const end = Math.min(args.end ?? start + MAX_LINES - 1, start + MAX_LINES - 1);
      if (end < start) return rejected;
      try {
        const target = path.join(root, name);
        if (await realpath(target) !== target) return rejected;
        const info = await lstat(target);
        if (info.isDirectory() && args.start === undefined && args.end === undefined) {
          const entries = (await readdir(target, { withFileTypes: true }))
            .filter(item => item.isFile() || item.isDirectory())
            .map(item => item.isDirectory() ? `${item.name}/` : item.name)
            .sort();
          return result(JSON.stringify(entries.slice(0, MAX_LINES)) + (entries.length > MAX_LINES ? "\nListing capped at 200 entries." : ""));
        }
        if (!info.isFile()) return rejected;
        const input = createReadStream(target, { encoding: "utf8", signal });
        const reader = createInterface({ input, crlfDelay: Infinity });
        const lines = [], lineNumbers = [];
        let number = 0, bytes = 0, truncated = false;
        try {
          for await (const text of reader) {
            if (++number < start) continue;
            if (number > end) { truncated = true; break; }
            const line = `${number}: ${text}\n`;
            if (text.includes("\0") || text.includes("\ufffd")) return rejected;
            bytes += Buffer.byteLength(line);
            if (bytes > MAX_BYTES) { truncated = true; break; }
            lines.push(line);
            lineNumbers.push(number);
          }
        } finally {
          reader.close();
          input.destroy();
        }
        if (truncated) lines.push(`Output bounded; next line: ${start + lineNumbers.length}.`);
        return result(lines.join("") || "No lines in this range.", {
          displayContent: { startLine: start, lineNumbers },
          truncation: { truncated, outputLines: lineNumbers.length },
        });
      } catch {
        return rejected;
      }
    },
  });
}

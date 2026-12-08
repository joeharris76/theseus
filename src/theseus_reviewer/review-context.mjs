import { spawn } from "node:child_process";
import { constants, readFileSync } from "node:fs";
import { open } from "node:fs/promises";
import path from "node:path";

const MAX_LINES = 200;
const MAX_LINE_BYTES = 36_864;
const MAX_BYTES = 38_000;
const TOOL = "review_context";
const rejected = { isError: true, content: [{ type: "text", text: "Not readable in the review context." }] };
const result = (text, details) => ({ content: [{ type: "text", text }], details });

function listDirectory(inventory, name) {
  const prefix = name === "." ? "" : `${name}/`;
  const entries = [];
  let bytes = 2; // JSON brackets
  for (const file of inventory) {
    if (!file.startsWith(prefix) || file.length === prefix.length) continue;
    const slash = file.indexOf("/", prefix.length);
    const entry = file.slice(prefix.length, slash === -1 ? undefined : slash + 1);
    const encoded = JSON.stringify(entry);
    if (encoded === entries.at(-1)) continue;
    const cost = Buffer.byteLength(encoded) + (entries.length ? 1 : 0);
    if (entries.length === MAX_LINES || bytes + cost > MAX_BYTES) {
      return result(`[${entries.join(",")}]\nListing bounded.`);
    }
    entries.push(encoded);
    bytes += cost;
  }
  return entries.length || name === "." ? result(`[${entries.join(",")}]`) : rejected;
}

async function readLines(input, start, end) {
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const lines = [], lineNumbers = [];
  let number = 1, bytes = 0, length = 0;
  const fragments = [];

  function finishLine() {
    const data = fragments.length > 1 ? Buffer.concat(fragments, length) : fragments[0];
    const text = decoder.decode(data);
    if (text.includes("\0")) throw new Error("not text");
    lines.push(`${number}: ${text}\n`);
    lineNumbers.push(number);
    bytes += String(number).length + 3 + length;
    length = 0;
    fragments.length = 0;
  }

  async function collect() {
    for await (const chunk of input) {
      for (let offset = 0; offset < chunk.length;) {
        if (number > end) return true;
        const lf = chunk.indexOf(10, offset);
        const stop = lf === -1 ? chunk.length : lf;
        if (number >= start) {
          const count = stop - offset;
          if (length + count > MAX_LINE_BYTES || bytes + length + count + String(number).length + 3 > MAX_BYTES) {
            return true;
          }
          if (count) fragments.push(chunk.subarray(offset, stop));
          length += count;
          if (lf !== -1) finishLine();
        }
        if (lf === -1) break;
        number++;
        offset = lf + 1;
      }
    }
    if (length) finishLine(); // A final unterminated line is complete at EOF.
    return false;
  }

  const truncated = await collect();
  if (truncated) lines.push(`Output bounded; next line: ${start + lineNumbers.length}.`);
  return result(lines.join("") || "No lines in this range.", {
    displayContent: { startLine: start, lineNumbers },
    truncation: { truncated, outputLines: lineNumbers.length },
  });
}

async function readBlob(oid, checkout, env, start, end, signal) {
  if (typeof oid !== "string" || oid.length !== 40 || !/^[0-9a-f]+$/.test(oid)) return rejected;
  const child = spawn("git", ["cat-file", "blob", oid], {
    cwd: checkout, env, signal, killSignal: "SIGKILL", stdio: ["ignore", "pipe", "ignore"],
  });
  let failed = false;
  child.on("error", () => { failed = true; });
  const closed = new Promise(resolve => child.once("close", resolve));
  try {
    const output = await readLines(child.stdout, start, end);
    if (!output.details.truncation.truncated && await closed !== 0) return rejected;
    signal?.throwIfAborted();
    return failed ? rejected : output;
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    await closed;
  }
}

async function readArtifact(target, start, end, signal) {
  if (typeof target !== "string" || !path.isAbsolute(target)) return rejected;
  const file = await open(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    if (!(await file.stat()).isFile()) return rejected;
    return await readLines(file.createReadStream({ signal }), start, end);
  } finally {
    await file.close();
  }
}

export default function (pi) {
  const manifest = process.env.THESEUS_REVIEW_VIEW;
  if (!manifest || !path.isAbsolute(manifest)) throw new Error("missing review context manifest");
  const { checkout, files, artifacts } = JSON.parse(readFileSync(manifest, "utf8"));
  if (typeof checkout !== "string" || !path.isAbsolute(checkout)) throw new Error("invalid review context checkout");
  const inventory = [...Object.keys(files), ...Object.keys(artifacts)].sort();
  const env = {
    ...process.env, GIT_NO_REPLACE_OBJECTS: "1", GIT_NO_LAZY_FETCH: "1", GIT_ALLOW_PROTOCOL: "",
  };
  pi.registerTool({
    name: TOOL,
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
      const start = args.start ?? 1;
      const end = Math.min(args.end ?? start + MAX_LINES - 1, start + MAX_LINES - 1);
      if (end < start) return rejected;
      try {
        signal?.throwIfAborted();
        if (Object.hasOwn(artifacts, name)) return await readArtifact(artifacts[name], start, end, signal);
        if (Object.hasOwn(files, name)) return await readBlob(files[name], checkout, env, start, end, signal);
        if (args.start === undefined && args.end === undefined) return listDirectory(inventory, name);
        return rejected;
      } catch {
        return rejected;
      }
    },
  });
  pi.on("session_start", () => pi.setActiveTools([TOOL]));
  pi.on("tool_call", event => event.toolName === TOOL ? undefined : {
    block: true, reason: "The context reader is the only tool allowed in a scoped review.",
  });
}

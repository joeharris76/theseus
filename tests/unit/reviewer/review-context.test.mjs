import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import register from "../../../src/theseus_reviewer/review-context.mjs";

test("review_context reads only literal indexed paths and credits complete LF lines", async () => {
  const checkout = mkdtempSync(path.join(tmpdir(), "theseus-context-"));
  const manifest = path.join(checkout, "manifest.json");
  const previous = process.env.THESEUS_REVIEW_VIEW;
  const git = (args, input) => execFileSync("git", args, { cwd: checkout, encoding: "utf8", input }).trim();
  const blob = text => git(["hash-object", "-w", "--stdin"], text);
  try {
    git(["init", "-q"]);
    const ordinary = blob("one\rstill one\n\nthree");
    const longLine = "x".repeat(36_864);
    git(["replace", ordinary, blob("replacement\n")]);
    const patch = path.join(checkout, "patch");
    const link = path.join(checkout, "link");
    writeFileSync(patch, "filtered\n");
    symlinkSync(patch, link);
    writeFileSync(manifest, JSON.stringify({
      checkout,
      files: { ["__proto__"]: ordinary, "dir/a:b\\c": ordinary, "long": blob(`${longLine}\n${longLine}\n`),
        "oversized": blob(`${longLine}x\n`) },
      artifacts: { "file.patch": patch, "symlink.patch": link },
    }));
    process.env.THESEUS_REVIEW_VIEW = manifest;
    let tool;
    const lineNumber = { int: () => lineNumber, min: () => lineNumber, max: () => lineNumber, optional: () => lineNumber };
    register({ zod: { object: fields => fields, string: () => String, number: () => lineNumber },
      registerTool: value => { tool = value; }, on: () => {} });
    const read = (name, range, signal) => tool.execute("test", { path: name, ...range }, signal);
    const text = output => output.content[0].text;
    const first = await read("dir/a:b\\c", { start: 1, end: 1 });
    assert.deepEqual(first.details.displayContent, { startLine: 1, lineNumbers: [1] });
    assert.equal(text(first), "1: one\rstill one\nOutput bounded; next line: 2.");
    assert.equal(text(await read("__proto__", { start: 2 })), "2: \n3: three\n");
    assert.deepEqual(JSON.parse(text(await read("dir"))), ["a:b\\c"]);
    for (const missing of ["constructor", "./dir/a:b\\c", "patch", patch, "symlink.patch"]) {
      assert.equal((await read(missing)).isError, true, missing);
    }
    assert.equal(text(await read("file.patch")), "1: filtered\n");
    const long = await read("long");
    assert.deepEqual(long.details.displayContent.lineNumbers, [1]);
    assert.equal(text(long), `1: ${longLine}\nOutput bounded; next line: 2.`);
    assert.deepEqual((await read("oversized")).details.displayContent.lineNumbers, []);
    assert.equal((await read("long", {}, AbortSignal.abort())).isError, true);
  } finally {
    if (previous === undefined) delete process.env.THESEUS_REVIEW_VIEW;
    else process.env.THESEUS_REVIEW_VIEW = previous;
    rmSync(checkout, { recursive: true, force: true });
  }
});

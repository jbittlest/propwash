// Static checks on src/propwash/web/static/ that a browser would otherwise catch late:
// CSP compliance of index.html, the module import graph, element ids and icon names the
// scripts rely on, and no HTML-string sinks outside markdown.js's sanitized path.
// Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { join } from "node:path";

const STATIC = fileURLToPath(new URL("../../src/propwash/web/static/", import.meta.url));
const read = (f) => readFileSync(join(STATIC, f), "utf8");
const html = read("index.html");
const ours = readdirSync(STATIC).filter((f) => f.endsWith(".js"));

test("index.html has no inline scripts, handlers or style attributes (CSP: script-src/style-src 'self')", () => {
  for (const m of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
    assert.match(m[1], /\bsrc=/, "inline <script>");
    assert.equal(m[2].trim(), "", "script with a body");
  }
  assert.ok(!/<style\b/i.test(html), "inline <style>");
  assert.ok(!/\sstyle\s*=/i.test(html), "style attribute");
  assert.ok(!/\son[a-z]+\s*=/i.test(html), "inline event handler");
  assert.ok(!/(src|href)\s*=\s*"(https?:)?\/\//i.test(html), "external resource");
});

test("every relative module import resolves to a file in static/", () => {
  for (const f of ours) {
    for (const m of read(f).matchAll(/\bfrom\s+"(\.[^"]+)"/g)) {
      assert.ok(existsSync(join(STATIC, m[1])), `${f} imports missing ${m[1]}`);
    }
    assert.ok(!/\bimport\(/.test(read(f)), `${f}: dynamic import`);
  }
  const entry = /<script type="module" src="static\/([^"]+)"/.exec(html);
  assert.ok(entry && existsSync(join(STATIC, entry[1])), "module entry point");
});

test("every element id the scripts look up exists in index.html", () => {
  const ids = new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]));
  const wanted = new Set();
  for (const f of ours) for (const m of read(f).matchAll(/(?:byId|getElementById)\("([^"]+)"\)/g)) wanted.add(m[1]);
  assert.ok(wanted.size > 20, `found only ${wanted.size} lookups`);
  for (const id of wanted) assert.ok(ids.has(id), `#${id} is looked up but not in index.html`);
});

test("every icon the scripts use has a symbol in the sprite", () => {
  const symbols = new Set([...html.matchAll(/<symbol id="i-([a-z-]+)"/g)].map((m) => m[1]));
  for (const f of ours) {
    for (const call of read(f).matchAll(/\bicon\(([^()]*)\)/g)) {
      // Only literals in value position: the first argument or a ternary branch, not the
      // operands of a comparison (a.kind === "cli_text") or the class argument after a comma.
      for (const lit of call[1].matchAll(/(?:^|[?:])\s*"([^"]+)"/g)) {
        assert.ok(symbols.has(lit[1]), `${f}: icon "${lit[1]}" has no <symbol id="i-${lit[1]}">`);
      }
    }
  }
});

test("no HTML-string sinks or eval in our scripts", () => {
  for (const f of ours) {
    const src = read(f);
    for (const bad of [/\.innerHTML\s*=/, /\.outerHTML\s*=/, /insertAdjacentHTML/, /document\.write/, /\beval\(/, /new Function\(/, /setAttribute\(\s*"style"/]) {
      assert.ok(!bad.test(src), `${f}: ${bad}`);
    }
  }
});

test("native replaceChildren never gets arrays or nulls (it would render them as text)", () => {
  for (const f of ours) {
    read(f).split("\n").forEach((line, i) => {
      if (!line.includes("replaceChildren(")) return;
      assert.ok(!/:\s*null/.test(line), `${f}:${i + 1} passes a possible null; use replace() from dom.js`);
      for (const m of line.matchAll(/(\.\.\.)?[\w.]+\.map\(/g)) assert.ok(m[1], `${f}:${i + 1} passes an array; spread it or use replace()`);
    });
  }
});

test("vendored files match the hashes in vendor/README.md", async () => {
  const { createHash } = await import("node:crypto");
  const readme = read("vendor/README.md");
  const rows = [...readme.matchAll(/^\| `([^`]+)` \|.*\| `([0-9a-f]{64})` \|$/gm)];
  assert.ok(rows.length >= 2);
  for (const [, file, sha] of rows) {
    const got = createHash("sha256").update(readFileSync(join(STATIC, "vendor", file))).digest("hex");
    assert.equal(got, sha, file);
  }
});

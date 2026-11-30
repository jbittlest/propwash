// Markdown rendering safety (src/propwash/web/static/markdown.js). Node has no DOM, so
// DOMPurify can't run here; these tests pin the first layer, which must be safe on its
// own: raw HTML escaped, only http(s)/mailto links, images only for this server's plots.
// Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { PLOT_PATH, renderInto, renderMarkdown, safeHref, safeImageSrc } from "../../src/propwash/web/static/markdown.js";

const PLOT = "/api/files/0123456789abcdef0123456789abcdef/plots/gyro_spectrum_log1.png";

// Every tag and attribute the renderer may emit, and what URL attributes may hold.
const TAGS = new Set(["p", "a", "img", "em", "strong", "del", "code", "pre", "br", "hr", "ul", "ol", "li", "blockquote",
  "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "tr", "th", "td", "input"]);
const ATTRS = new Set(["href", "title", "target", "rel", "src", "alt", "loading", "class", "align", "start", "checked", "disabled", "type"]);
const URL_OK = /^(https?:|mailto:|\/api\/files\/[0-9a-f]{32}\/plots\/)/i;

const decode = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");

/** Walk the tags in an HTML string and check each against the allowlists. */
function assertSafe(html, input) {
  const tagRe = /<\/?([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>/g;
  let m;
  while ((m = tagRe.exec(html))) {
    const [, name, rest] = m;
    const tag = name.toLowerCase();
    assert.ok(TAGS.has(tag), `unexpected <${tag}> for ${JSON.stringify(input)}: ${html}`);
    const attrRe = /([^\s=/]+)(?:="([^"]*)")?/g;
    let a;
    while ((a = attrRe.exec(rest))) {
      const attr = a[1].toLowerCase();
      assert.ok(ATTRS.has(attr), `unexpected attribute ${attr} on <${tag}> for ${JSON.stringify(input)}: ${html}`);
      if (attr === "href" || attr === "src") {
        const v = decode(a[2] ?? "");
        assert.match(v, URL_OK, `unsafe ${attr}=${JSON.stringify(v)} for ${JSON.stringify(input)}`);
      }
      if (tag === "a" && attr === "target") assert.equal(a[2], "_blank");
      if (tag === "a" && attr === "rel") assert.equal(a[2], "noopener noreferrer");
      if (attr === "class") assert.match(a[2], /^language-/);
    }
    if (tag === "input") assert.match(rest, /type="checkbox"/);
  }
}

const NASTY = [
  "<script>alert(1)</script>",
  "hi <script>alert(1)</script> there",
  "<script>\nalert(1)\n</script>",
  "<img src=x onerror=alert(1)>",
  "text <img src=x onerror=alert(1)> text",
  "<svg onload=alert(1)><circle/></svg>",
  "<iframe src=\"https://evil.example\"></iframe>",
  "<a href=\"javascript:alert(1)\">x</a>",
  "<div style=\"background:url(javascript:alert(1))\">x</div>",
  "<style>body{display:none}</style>",
  "[x](javascript:alert(1))",
  "[x](JaVaScRiPt:alert(1))",
  "[x](  javascript:alert(1)  )",
  "[x](<javascript:alert(1)>)",
  "[x](java\tscript:alert(1))",
  "[x](&#106;avascript:alert(1))",
  "[x](&#x6A;avascript:alert(1))",
  "[x](vbscript:msgbox(1))",
  "[x](data:text/html,<script>alert(1)</script>)",
  "[x](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
  "[x](file:///etc/passwd)",
  "[x](//evil.example/path)",
  "[x](/relative/path)",
  "[x](#anchor)",
  "<javascript:alert(1)>",
  "[x]: javascript:alert(1)\n\n[link][x]",
  "![a](javascript:alert(1))",
  "![a](https://tracker.example/pixel.png)",
  "![a](data:image/svg+xml,<svg onload=alert(1)>)",
  "[ok](https://betaflight.com \"t\\\"itle onmouseover=alert(1)\")",
  "[x\" onmouseover=\"alert(1)](https://example.com)",
  "```\"><script>alert(1)</script>\ncode\n```",
  "```js onerror=alert(1)\ncode\n```",
  "`<script>alert(1)</script>`",
  "| a | b |\n|:-|-:|\n| <img src=x onerror=alert(1)> | [x](javascript:alert(1)) |",
  "- [x] done\n- [ ] <b onclick=alert(1)>todo</b>",
  "> quote <iframe src=//evil.example>",
  "**bold <em onmouseover=alert(1)>x</em>**",
];

test("nothing in the corpus produces a tag, attribute or URL outside the allowlist", () => {
  for (const input of NASTY) assertSafe(renderMarkdown(input), input);
});

test("script tags come out as text, not elements", () => {
  const html = renderMarkdown("hi <script>alert(1)</script> there");
  assert.ok(!/<script/i.test(html));
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
});

test("onerror and other handlers never appear inside a tag", () => {
  for (const input of ["<img src=x onerror=alert(1)>", "<b onclick=alert(1)>x</b>", "<svg onload=alert(1)>"]) {
    const html = renderMarkdown(input);
    assert.ok(!/<[^>]*\son[a-z]+\s*=/i.test(html), html);
  }
});

test("javascript: links lose their href but keep their text", () => {
  for (const input of ["[click](javascript:alert(1))", "[click](JAVASCRIPT:alert(1))", "[click](java\nscript:alert(1))"]) {
    const html = renderMarkdown(input);
    assert.ok(!/href|<a\s/i.test(html), html);
  }
  assert.equal(renderMarkdown("[click](javascript:alert(1))").trim(), "<p>click</p>");
});

test("good links open in a new tab without an opener or referrer", () => {
  const html = renderMarkdown("See [the docs](https://betaflight.com/docs/wiki \"Docs\") and https://ardupilot.org/copter/.");
  assert.match(html, /<a href="https:\/\/betaflight\.com\/docs\/wiki" title="Docs" target="_blank" rel="noopener noreferrer">the docs<\/a>/);
  assert.match(html, /<a href="https:\/\/ardupilot\.org\/copter\/" target="_blank" rel="noopener noreferrer">/);
});

test("images render only for this server's plot URLs; others become links", () => {
  assert.match(renderMarkdown(`![gyro](${PLOT})`), new RegExp(`<img src="${PLOT}" alt="gyro" loading="lazy">`));
  const ext = renderMarkdown("![pic](https://example.com/p.png)");
  assert.ok(!/<img/.test(ext));
  assert.match(ext, /<a href="https:\/\/example\.com\/p\.png"[^>]*>pic<\/a>/);
  assert.equal(renderMarkdown("![pic](javascript:alert(1))").trim(), "<p>pic</p>");
});

test("safeHref and safeImageSrc", () => {
  assert.equal(safeHref("https://example.com/a b"), "https://example.com/a%20b");
  assert.equal(safeHref("mailto:a@b.co"), "mailto:a@b.co");
  assert.equal(safeHref(PLOT), PLOT);
  for (const bad of ["javascript:alert(1)", " javascript:alert(1)", "\u0000javascript:alert(1)", "java\tscript:x", "data:text/html,x",
    "/relative", "//evil.example", "ftp://x", "", null, undefined, 42]) {
    assert.equal(safeHref(bad), null, JSON.stringify(bad));
  }
  assert.equal(safeImageSrc(PLOT), PLOT);
  assert.equal(safeImageSrc("/api/files/../../etc/passwd.png"), null);
  assert.equal(safeImageSrc("/api/files/0123456789abcdef0123456789abcdef/plots/a.svg"), null);
  assert.ok(PLOT_PATH.test(PLOT));
});

test("ordinary markdown still renders: tables, code, lists", () => {
  const html = renderMarkdown("## Filters\n\n| a | b |\n|--|--|\n| 1 | 2 |\n\n```\nset dyn_notch_count = 2\n```\n\n- one\n- two");
  assert.match(html, /<h2>Filters<\/h2>/);
  assert.match(html, /<table>/);
  assert.match(html, /<pre><code>set dyn_notch_count = 2\n<\/code><\/pre>/);
  assert.match(html, /<li>two<\/li>/);
  assertSafe(html, "ordinary");
});

test("without a DOM (no DOMPurify) renderInto falls back to plain text", () => {
  const el = { textContent: "" };
  renderInto(el, "<b>bold</b> **md**");
  assert.equal(el.textContent, "<b>bold</b> **md**");
});

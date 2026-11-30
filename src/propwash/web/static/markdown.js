/**
 * Markdown rendering for model output: marked for parsing, DOMPurify on every render.
 *
 * Two layers, so the Node tests can check the first without a DOM:
 * 1. The marked renderer is safe by construction: raw HTML in the markdown is shown as
 *    text, links keep only http(s)/mailto URLs (validated with the WHATWG URL parser the
 *    browser itself uses), and images only render for this server's own plot URLs (the
 *    page loads nothing cross-origin; other image URLs become plain links).
 * 2. DOMPurify sanitizes the HTML again in the browser with a matching URI allowlist, no
 *    style attributes (the CSP forbids inline styles) and new-tab links. If it can't run,
 *    the text is shown unrendered rather than trusted.
 */

import { Marked } from "./vendor/marked.esm.js";
import DOMPurify from "./vendor/purify.es.js";

export const PLOT_PATH = /^\/api\/files\/[0-9a-f]{32}\/plots\/[A-Za-z0-9_.-]+\.png$/;
const LINK_PROTOCOLS = new Set(["http:", "https:", "mailto:"]);

export function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

/** The URL to put in an href, or null if it isn't an absolute http(s)/mailto URL or a plot. */
export function safeHref(href) {
  if (typeof href !== "string") return null;
  if (PLOT_PATH.test(href)) return href;
  try {
    const u = new URL(href);  // no base: relative and scheme-less URLs are rejected
    return LINK_PROTOCOLS.has(u.protocol) ? u.href : null;
  } catch {
    return null;
  }
}

export function safeImageSrc(src) {
  return typeof src === "string" && PLOT_PATH.test(src) ? src : null;
}

function anchor(href, inner, title) {
  const t = title ? ` title="${escapeHtml(title)}"` : "";
  return `<a href="${escapeHtml(href)}"${t} target="_blank" rel="noopener noreferrer">${inner}</a>`;
}

const marked = new Marked({ gfm: true, breaks: false, async: false });
marked.use({
  renderer: {
    html({ text }) {
      return escapeHtml(text);
    },
    link({ href, title, tokens, text, autolink }) {
      const inner = autolink || !tokens ? escapeHtml(text) : this.parser.parseInline(tokens);
      const safe = safeHref(href);
      return safe ? anchor(safe, inner, title) : inner;
    },
    image({ href, title, text }) {
      const alt = text || "image";
      const src = safeImageSrc(href);
      if (src) {
        const t = title ? ` title="${escapeHtml(title)}"` : "";
        return `<img src="${escapeHtml(src)}" alt="${escapeHtml(alt)}"${t} loading="lazy">`;
      }
      const link = safeHref(href);
      return link ? anchor(link, escapeHtml(alt), title) : escapeHtml(alt);
    },
  },
});

/** Markdown to an HTML string (layer 1). Never throws; bad input renders as text. */
export function renderMarkdown(src) {
  try {
    return marked.parse(String(src ?? ""));
  } catch {
    return `<p>${escapeHtml(src)}</p>`;
  }
}

export const PURIFY_CONFIG = Object.freeze({
  RETURN_DOM_FRAGMENT: true,
  FORBID_ATTR: ["style"],
  FORBID_TAGS: ["style", "form", "button", "textarea", "select", "iframe", "object", "embed", "svg", "math"],
  ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|\/api\/files\/[0-9a-f]{32}\/plots\/)/i,
});

let purifier;

function getPurifier() {
  if (purifier !== undefined) return purifier;
  purifier = null;
  if (typeof window === "undefined" || !window.document) return purifier;
  const p = DOMPurify(window);
  if (!p.isSupported) return purifier;
  p.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName === "A") {
      if (node.hasAttribute("href")) {
        node.setAttribute("target", "_blank");
        node.setAttribute("rel", "noopener noreferrer");
      } else {
        node.removeAttribute("target");
      }
    } else if (node.tagName === "IMG") {
      node.setAttribute("loading", "lazy");
      node.setAttribute("decoding", "async");
    }
  });
  purifier = p;
  return purifier;
}

/** Wrap each <pre> with a language label and a copy button (wired by delegation in app.js). */
function decorateCodeBlocks(root) {
  for (const pre of root.querySelectorAll("pre")) {
    const code = pre.querySelector("code");
    const lang = /(?:^|\s)language-([\w+-]+)/.exec(code?.className || "")?.[1] || "";
    const wrap = document.createElement("div");
    wrap.className = "codeblock";
    const bar = document.createElement("div");
    bar.className = "codeblock-bar";
    const label = document.createElement("span");
    label.className = "codeblock-lang";
    label.textContent = lang || "text";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "copy-btn";
    btn.dataset.action = "copy-code";
    btn.textContent = "Copy";
    bar.append(label, btn);
    pre.replaceWith(wrap);
    wrap.append(bar, pre);
  }
  for (const table of root.querySelectorAll("table")) {
    const scroller = document.createElement("div");
    scroller.className = "table-scroll";
    table.replaceWith(scroller);
    scroller.append(table);
  }
}

/** Render markdown into an element, replacing its children. */
export function renderInto(el, src) {
  const p = getPurifier();
  if (!p) {
    el.textContent = String(src ?? "");  // fail closed: no sanitizer, no HTML
    return;
  }
  const frag = p.sanitize(renderMarkdown(src), PURIFY_CONFIG);
  decorateCodeBlocks(frag);
  el.replaceChildren(frag);
}

/**
 * Coalesce streaming updates to one render per animation frame (and at most one per
 * minInterval ms), since each render re-parses and re-sanitizes the whole block.
 */
export function streamRenderer(el, { minInterval = 40, onRender } = {}) {
  let text = "";
  let pending = false;
  let last = 0;
  const raf = globalThis.requestAnimationFrame ?? ((cb) => setTimeout(() => cb(Date.now()), 16));
  const clock = () => globalThis.performance?.now() ?? Date.now();

  function frame() {
    if (!pending) return;
    if (clock() - last < minInterval) {
      raf(frame);
      return;
    }
    pending = false;
    last = clock();
    renderInto(el, text);
    onRender?.();
  }

  return {
    get text() {
      return text;
    },
    get pending() {
      return pending;
    },
    set(value) {
      text = value;
      if (!pending) {
        pending = true;
        raf(frame);
      }
    },
    flush() {
      pending = false;
      last = clock();
      renderInto(el, text);
      onRender?.();
    },
  };
}

/**
 * DOM building without HTML strings: the page's CSP allows no inline handlers or style
 * attributes, and model/user text must only ever land in textContent (markdown goes
 * through markdown.js instead).
 */

const SVG_NS = "http://www.w3.org/2000/svg";

/**
 * h("button", {class: "btn", type: "button", onclick: fn}, "Label", child...)
 * Props: class, text, dataset, on<event> (functions), style (object, set via CSSOM),
 * booleans (true sets an empty attribute, false/null skips), anything else as an attribute.
 */
export function h(tag, props = null, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k === "dataset") Object.assign(el.dataset, v);
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (k === "value") el.value = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

/**
 * Like el.replaceChildren(), but flattens arrays and skips null/false. The native call
 * would turn an array or a null into a text node ("[object HTMLOptionElement]", "null").
 */
export function replace(el, ...children) {
  el.replaceChildren();
  return append(el, children);
}

/** An icon from the sprite in index.html. */
export function icon(name, cls = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

export function spinner() {
  return h("span", { class: "spinner", "aria-hidden": "true" });
}

/** Move focus without scrolling the page when the element is already visible. */
export function focus(el) {
  if (!el) return;
  try {
    el.focus({ preventScroll: false });
  } catch {
    el.focus();
  }
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = h("textarea", { class: "visually-hidden", "aria-hidden": "true" });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch { /* unsupported */ }
    ta.remove();
    return ok;
  }
}

/** Offer a generated file for download (Blob + temporary link; no network involved). */
export function downloadText(filename, text, type = "text/markdown") {
  const url = URL.createObjectURL(new Blob([text], { type: `${type};charset=utf-8` }));
  const a = h("a", { href: url, download: filename, class: "visually-hidden" });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

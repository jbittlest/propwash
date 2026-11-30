/**
 * Python-compatible helpers, so tool results are byte-for-byte what the server sends:
 * json.dumps(data, ensure_ascii=False, separators=(",", ":")) of the same Python objects.
 *
 * JSON stored in the index (allowed, extra, details, ...) is parsed order-preserving: a JS
 * object would move integer-like keys ("-1", "0", "10") into numeric order, and Python keeps
 * them as written. Numbers keep their source text, which Python's json.dumps wrote, so
 * re-serializing them gives the same digits.
 */

export class OrderedObj {
  constructor(entries = []) {
    this.entries = entries;
  }
  get size() {
    return this.entries.length;
  }
  get(key) {
    for (const [k, v] of this.entries) if (k === key) return v;
    return undefined;
  }
}

export class RawNum {
  constructor(raw) {
    this.raw = raw;
  }
}

class JSONError extends Error {}

/** json.loads that keeps key order and number text. Throws JSONError on bad input. */
export function parseJSON(text) {
  let i = 0;
  const ws = () => {
    while (i < text.length) {
      const c = text.charCodeAt(i);
      if (c === 32 || c === 9 || c === 10 || c === 13) i++;
      else break;
    }
  };
  const fail = () => {
    throw new JSONError(`bad JSON at ${i}`);
  };
  const numRe = /-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?/y;
  const value = () => {
    ws();
    const c = text[i];
    if (c === "{") {
      i++;
      const entries = [];
      ws();
      if (text[i] === "}") {
        i++;
        return new OrderedObj(entries);
      }
      for (;;) {
        ws();
        if (text[i] !== '"') fail();
        const k = string();
        ws();
        if (text[i] !== ":") fail();
        i++;
        const v = value();
        const at = entries.findIndex((e) => e[0] === k);  // Python: the last duplicate wins, in the first's place
        if (at >= 0) entries[at][1] = v;
        else entries.push([k, v]);
        ws();
        if (text[i] === ",") i++;
        else if (text[i] === "}") {
          i++;
          return new OrderedObj(entries);
        } else fail();
      }
    }
    if (c === "[") {
      i++;
      const out = [];
      ws();
      if (text[i] === "]") {
        i++;
        return out;
      }
      for (;;) {
        out.push(value());
        ws();
        if (text[i] === ",") i++;
        else if (text[i] === "]") {
          i++;
          return out;
        } else fail();
      }
    }
    if (c === '"') return string();
    if (text.startsWith("true", i)) return (i += 4), true;
    if (text.startsWith("false", i)) return (i += 5), false;
    if (text.startsWith("null", i)) return (i += 4), null;
    if (text.startsWith("NaN", i)) return (i += 3), new RawNum("NaN");
    if (text.startsWith("Infinity", i)) return (i += 8), new RawNum("Infinity");
    if (text.startsWith("-Infinity", i)) return (i += 9), new RawNum("-Infinity");
    numRe.lastIndex = i;
    const m = numRe.exec(text);
    if (!m) fail();
    i += m[0].length;
    return new RawNum(m[0]);
  };
  const string = () => {
    // text[i] is the opening quote
    let j = i + 1;
    let simple = true;
    while (j < text.length) {
      const c = text.charCodeAt(j);
      if (c === 34) break;
      if (c === 92) simple = false;
      if (c < 32) fail();  // Python's strict json.loads refuses raw control characters
      j += c === 92 ? 2 : 1;
    }
    if (j >= text.length) fail();
    const raw = text.slice(i, j + 1);
    i = j + 1;
    return simple ? raw.slice(1, -1) : JSON.parse(raw);
  };
  const v = value();
  ws();
  if (i !== text.length) fail();
  return v;
}

// The native parser gives the same result where there are no fractions or exponents (1.0
// must stay "1.0") and no integers too long for a double; the tests can also match inside
// strings, which only costs the fast path. Integer-like object keys ("0", "10") would be
// reordered by a JS object, so they are parsed with a NUL prefix and turned into OrderedObj.
const NUMBERS_SLOW = /[0-9][.eE]|[0-9]{16}/;
const INT_KEY = /"(?:0|[1-9][0-9]*)"(?=\s*:)/g;
const HAS_INT_KEY = /"(?:0|[1-9][0-9]*)"\s*:/;

function ordered(v) {
  if (Array.isArray(v)) return v.map(ordered);
  if (v === null || typeof v !== "object") return v;
  return new OrderedObj(Object.entries(v).map(([k, x]) => [k.charCodeAt(0) === 0 ? k.slice(1) : k, ordered(x)]));
}

const STRINGS = /"(?:[^"\\]|\\.)*"/g;

/** json.loads, or `fallback` (the text itself by default) when it isn't JSON. */
export function loadsOr(text, fallback = text) {
  if (!NUMBERS_SLOW.test(text) || !NUMBERS_SLOW.test(text.replace(STRINGS, '""'))) {
    try {
      if (!HAS_INT_KEY.test(text)) return JSON.parse(text);
      return ordered(JSON.parse(text.replace(INT_KEY, (m) => '"\\u0000' + m.slice(1))));
    } catch { /* NaN, Infinity or not JSON: the full parser decides */ }
  }
  try {
    return parseJSON(text);
  } catch (e) {
    if (e instanceof JSONError || e instanceof SyntaxError) return fallback;
    throw e;
  }
}

/** json.dumps(v, ensure_ascii=False, separators=(",", ":")). */
export function dumps(v) {
  if (v === null || v === undefined) return "null";
  if (v === true) return "true";
  if (v === false) return "false";
  if (typeof v === "number") return Number.isFinite(v) ? String(v) : v > 0 ? "Infinity" : v < 0 ? "-Infinity" : "NaN";
  if (typeof v === "string") return JSON.stringify(v);
  if (v instanceof RawNum) return v.raw;
  if (Array.isArray(v)) return "[" + v.map(dumps).join(",") + "]";
  if (v instanceof OrderedObj) return "{" + v.entries.map(([k, x]) => JSON.stringify(k) + ":" + dumps(x)).join(",") + "}";
  if (v instanceof Map) return "{" + [...v].map(([k, x]) => JSON.stringify(String(k)) + ":" + dumps(x)).join(",") + "}";
  return "{" + Object.keys(v).map((k) => JSON.stringify(k) + ":" + dumps(v[k])).join(",") + "}";
}

/** A parsed JSON object (either parser's form). */
export function isDict(v) {
  return v instanceof OrderedObj || (v !== null && typeof v === "object" && !Array.isArray(v) && !(v instanceof RawNum));
}

/** A parsed JSON object's [key, value] pairs, in order. */
export function dictEntries(v) {
  return v instanceof OrderedObj ? v.entries : Object.entries(v);
}

/** Python truthiness of a value from the index (strings, numbers, parsed JSON). */
export function truthy(v) {
  if (v === null || v === undefined || v === false || v === "" || v === 0) return false;
  if (Array.isArray(v)) return v.length > 0;
  if (v instanceof RawNum) return !/^-?0+(\.0*)?([eE].*)?$/.test(v.raw);
  if (isDict(v)) return dictEntries(v).length > 0;
  return true;
}

/** True for the values knowledge._row drops: None, "", [], {}. */
export function isEmpty(v) {
  return v === null || v === undefined || v === "" || (Array.isArray(v) && v.length === 0) ||
    (isDict(v) && dictEntries(v).length === 0);
}

/** str(v) as Python prints it. */
export function pyStr(v) {
  if (typeof v === "string") return v;
  return pyRepr(v);
}

/** repr(v) as Python prints it (strings, numbers, None/True/False, lists, dicts). */
export function pyRepr(v) {
  if (v === null || v === undefined) return "None";
  if (v === true) return "True";
  if (v === false) return "False";
  if (typeof v === "number") return String(v);
  if (v instanceof RawNum) return v.raw === "NaN" ? "nan" : v.raw === "Infinity" ? "inf" : v.raw === "-Infinity" ? "-inf" : v.raw;
  if (typeof v === "string") return reprStr(v);
  if (Array.isArray(v)) return "[" + v.map(pyRepr).join(", ") + "]";
  if (isDict(v)) return "{" + dictEntries(v).map(([k, x]) => reprStr(k) + ": " + pyRepr(x)).join(", ") + "}";
  return String(v);
}

const NONPRINTABLE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]/u;

function reprStr(s) {
  const q = s.includes("'") && !s.includes('"') ? '"' : "'";
  let out = q;
  for (const ch of s) {
    const c = ch.codePointAt(0);
    if (ch === "\\") out += "\\\\";
    else if (ch === q) out += "\\" + q;
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (c < 0x20 || c === 0x7f) out += "\\x" + c.toString(16).padStart(2, "0");
    else if (ch !== " " && NONPRINTABLE.test(ch)) {
      out += c <= 0xff ? "\\x" + c.toString(16).padStart(2, "0")
        : c <= 0xffff ? "\\u" + c.toString(16).padStart(4, "0") : "\\U" + c.toString(16).padStart(8, "0");
    } else out += ch;
  }
  return out + q;
}

const SURROGATE = /[\uD800-\uDFFF]/;

/** len(s) in code points. */
export function cpLen(s) {
  if (!SURROGATE.test(s)) return s.length;
  let n = 0;
  for (const _ of s) n++;  // eslint-disable-line no-unused-vars
  return n;
}

/** s[:n] in code points. */
export function cpSlice(s, n) {
  if (s.length <= n) return s;
  if (!SURROGATE.test(s.slice(0, 2 * n + 1))) return s.slice(0, n);
  let out = "";
  let k = 0;
  for (const ch of s) {
    if (k++ >= n) break;
    out += ch;
  }
  return out;
}

/** round(x) as Python 3 does it: halves go to the even neighbour. */
export function pyRound(x) {
  const f = Math.floor(x);
  const d = x - f;
  if (d > 0.5) return f + 1;
  if (d < 0.5) return f;
  return f % 2 === 0 ? f : f + 1;
}

/** "{:,}".format(n) */
export function thousands(n) {
  return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** knowledge._version_key, as a comparator. Ints sort before strings (Python would raise). */
export function versionKey(v) {
  return v.split(/[.\-]/).map((x) => (/^\d+$/.test(x) ? Number(x) : x));
}

export function compareKeys(a, b) {
  for (let i = 0; i < Math.min(a.length, b.length); i++) {
    const x = a[i];
    const y = b[i];
    if (x === y) continue;
    const tx = typeof x;
    const ty = typeof y;
    if (tx !== ty) return tx === "number" ? -1 : 1;
    return x < y ? -1 : 1;
  }
  return a.length - b.length;
}

export function compareVersions(a, b) {
  return compareKeys(versionKey(a), versionKey(b));
}

/** Python's default str ordering (code points). */
export function compareStr(a, b) {
  if (a === b) return 0;
  if (!SURROGATE.test(a) && !SURROGATE.test(b)) return a < b ? -1 : 1;
  const x = [...a];
  const y = [...b];
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    if (x[i] !== y[i]) return x[i].codePointAt(0) - y[i].codePointAt(0);
  }
  return x.length - y.length;
}

/** urllib.parse.quote(s) (safe="/"). */
export function quote(s) {
  let out = "";
  for (const b of new TextEncoder().encode(s)) {
    const c = String.fromCharCode(b);
    out += /[A-Za-z0-9_.\-~/]/.test(c) ? c : "%" + b.toString(16).toUpperCase().padStart(2, "0");
  }
  return out;
}

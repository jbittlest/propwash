/**
 * The rapidfuzz scorers knowledge.py uses (rapidfuzz 3.x, processor=None), so fuzzy matches
 * rank as they do on the server: fuzz.ratio, partial_ratio, token_set_ratio, WRatio and
 * process.extractOne. Each window or pair is scored with rapidfuzz's own formula, so equal
 * inputs give bit-identical floats; only the search for the best window is organized for
 * speed (a Worker on the free plan has ~10 ms of CPU per request):
 *
 * - LCS lengths are computed bit-parallel (Hyyrö) against a pattern built once per string;
 * - partial_ratio reads every prefix and suffix window in one pass each, and finds the best
 *   full-length window by bisection, as rapidfuzz's C++ does: sliding a window one place
 *   changes its LCS by at most one, so a stretch whose ends can't reach the best so far
 *   holds nothing better. A score cutoff prunes further when the caller only needs to know
 *   whether the result reaches it.
 *
 * Strings are compared by UTF-16 code unit; Python compares code points, which differs only
 * outside the Basic Multilingual Plane. One known difference: rapidfuzz's partial_ratio uses
 * a non-exhaustive heuristic when the shorter string is over 64 characters; this port always
 * finds the best alignment, so for such long needles it can score higher than the server.
 */

/**
 * Per-character match masks of a string, for LCS against many other strings. Patterns of up
 * to 64 characters (one or two 32-bit words) have their own unrolled loops; longer ones use
 * the general multi-word step.
 */
export class Pattern {
  constructor(s) {
    const len = s.length;
    this.s = s;
    this.len = len;
    this.words = Math.max(1, Math.ceil(len / 32));
    this.chars = new Set();
    this.lastMask = len % 32 ? 2 ** (len % 32) - 1 : 0xffffffff;
    if (this.words <= 2) {
      this.lo = new Int32Array(128);
      this.hi = new Int32Array(128);
      this.other = null;  // code >= 128 -> [lo, hi]
    } else {
      this.aw = new Array(128);
      this.mw = null;
      this.S = new Uint32Array(this.words);
    }
    for (let i = 0; i < len; i++) {
      const c = s.charCodeAt(i);
      this.chars.add(c);
      if (this.words <= 2) {
        const bit = 1 << (i & 31);
        if (c < 128) (i < 32 ? this.lo : this.hi)[c] |= bit;
        else {
          const e = (this.other ??= new Map()).get(c) || [0, 0];
          e[i < 32 ? 0 : 1] |= bit;
          this.other.set(c, e);
        }
      } else {
        let m = c < 128 ? this.aw[c] : this.mw?.get(c);
        if (!m) {
          m = new Uint32Array(this.words);
          if (c < 128) this.aw[c] = m;
          else (this.mw ??= new Map()).set(c, m);
        }
        m[i >>> 5] |= 1 << (i & 31);
      }
    }
  }

  /** LCS of this pattern and text[start:end]. */
  lcs(text, start = 0, end = text.length) {
    if (this.len === 0 || end <= start) return 0;
    return this.scan(text, start, end - start, 1, null, false);
  }

  /** LCS of this pattern and the ASCII name as fuzz sees it: name.lower().replace("_", " "). */
  lcsSpaced(name) {
    if (this.len === 0 || !name.length) return 0;
    return this.scan(name, 0, name.length, 1, null, true);
  }

  /**
   * LCS of this pattern with text[from], text[from+dir], ... (n characters), recorded after
   * each one: out[k] = LCS with the first k+1 of them.
   */
  running(text, from, n, dir, out) {
    if (this.len === 0) {
      out.fill(0, 0, n);
      return out;
    }
    this.scan(text, from, n, dir, out, false);
    return out;
  }

  /** The bit-parallel LCS (Hyyrö): S keeps a 0 bit per pattern position matched so far. */
  scan(text, from, n, dir, out, spaced) {
    const lastMask = this.lastMask;
    if (this.words === 1) {
      const lo = this.lo;
      const other = this.other;
      let S = 0xffffffff;
      for (let k = 0, i = from; k < n; k++, i += dir) {
        let c = text.charCodeAt(i);
        if (spaced) {
          if (c >= 65 && c <= 90) c += 32;
          else if (c === 95) c = 32;
        }
        const M = c < 128 ? lo[c] : other?.get(c)?.[0] | 0;
        if (M !== 0) S = ((S + ((S & M) >>> 0)) | (S & ~M)) >>> 0;
        if (out) out[k] = popcount((~S & lastMask) >>> 0);
      }
      return popcount((~S & lastMask) >>> 0);
    }
    if (this.words === 2) {
      const lo = this.lo;
      const hi = this.hi;
      const other = this.other;
      let S0 = 0xffffffff;
      let S1 = 0xffffffff;
      for (let k = 0, i = from; k < n; k++, i += dir) {
        let c = text.charCodeAt(i);
        if (spaced) {
          if (c >= 65 && c <= 90) c += 32;
          else if (c === 95) c = 32;
        }
        let M0;
        let M1;
        if (c < 128) {
          M0 = lo[c];
          M1 = hi[c];
        } else {
          const e = other?.get(c);
          M0 = e ? e[0] : 0;
          M1 = e ? e[1] : 0;
        }
        if (M0 !== 0 || M1 !== 0) {
          const sum0 = S0 + ((S0 & M0) >>> 0);
          const carry = sum0 > 0xffffffff ? 1 : 0;
          S0 = (sum0 | (S0 & ~M0)) >>> 0;
          S1 = ((S1 + ((S1 & M1) >>> 0) + carry) | (S1 & ~M1)) >>> 0;
        }
        if (out) out[k] = popcount(~S0 >>> 0) + popcount((~S1 & lastMask) >>> 0);
      }
      return popcount(~S0 >>> 0) + popcount((~S1 & lastMask) >>> 0);
    }
    this.S.fill(0xffffffff);
    for (let k = 0, i = from; k < n; k++, i += dir) {
      let c = text.charCodeAt(i);
      if (spaced) {
        if (c >= 65 && c <= 90) c += 32;
        else if (c === 95) c = 32;
      }
      this.step(c);
      if (out) out[k] = this.count();
    }
    return this.count();
  }

  step(c) {
    const m = c < 128 ? this.aw[c] : this.mw?.get(c);
    if (!m) return;
    const S = this.S;
    let carry = 0;
    for (let w = 0; w < this.words; w++) {
      const s = S[w];
      const M = m[w];
      const sum = s + ((s & M) >>> 0) + carry;
      carry = sum >= 4294967296 ? 1 : 0;
      S[w] = (sum | (s & ~M)) >>> 0;
    }
  }

  count() {
    let n = 0;
    const last = this.words - 1;
    for (let w = 0; w < this.words; w++) n += popcount((~this.S[w] & (w === last ? this.lastMask : 0xffffffff)) >>> 0);
    return n;
  }
}

function popcount(x) {
  x -= (x >>> 1) & 0x55555555;
  x = (x & 0x33333333) + ((x >>> 2) & 0x33333333);
  x = (x + (x >>> 4)) & 0x0f0f0f0f;
  return Math.imul(x, 0x01010101) >>> 24;
}

const cache = new Map();
/** A cached Pattern (query strings recur across calls; per-candidate strings shouldn't use this). */
export function pattern(s) {
  let p = cache.get(s);
  if (!p) {
    if (cache.size >= 256) cache.clear();
    cache.set(s, (p = new Pattern(s)));
  }
  return p;
}

function reversed(s) {
  let r = "";
  for (let i = s.length - 1; i >= 0; i--) r += s[i];
  return r;
}

/** Normalized Indel similarity (0..1) for an LCS of strings with lengths summing to lensum. */
function sim(lcs, lensum) {
  return lensum ? 1 - (lensum - 2 * lcs) / lensum : 1;
}

/** fuzz.ratio(a, b), with an optional prebuilt pattern of `a`. */
export function ratio(a, b, pa = null) {
  const lensum = a.length + b.length;
  if (lensum === 0) return 100;
  return sim((pa || pattern(a)).lcs(b), lensum) * 100;
}

/** rapidfuzz's _norm_distance, used by the token scorers. */
function normDistance(dist, lensum) {
  return lensum ? 100 - (100 * dist) / lensum : 100;
}

function split(s) {
  return s.split(/\s+/).filter(Boolean);
}

function cmp(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * fuzz.token_set_ratio(q, s) for one query against many strings: the query's tokens are
 * split once, and a string's sorted tokens can be passed in (cached by the caller).
 */
export class TokenSetQuery {
  constructor(q) {
    this.tokens = new Set(split(q));
    this.sorted = [...this.tokens].sort(cmp);
    this.joined = this.sorted.join(" ");
    this.p = pattern(this.joined);
  }

  /**
   * The score for a string given only its sorted unique tokens joined by single spaces (what
   * the export stores): most strings share no token with the query, and then that is all
   * token_set_ratio looks at.
   */
  scoreJoined(sJoined) {
    if (!this.tokens.size || !sJoined) return 0;
    let shared = false;
    for (const t of this.tokens) {
      for (let at = sJoined.indexOf(t); at >= 0; at = sJoined.indexOf(t, at + 1)) {
        const end = at + t.length;
        if ((at === 0 || sJoined.charCodeAt(at - 1) === 32) && (end === sJoined.length || sJoined.charCodeAt(end) === 32)) {
          shared = true;
          break;
        }
      }
      if (shared) break;
    }
    if (!shared) {
      const lensum = this.joined.length + sJoined.length;
      return normDistance(lensum - 2 * this.p.lcs(sJoined), lensum);
    }
    return this.score(sJoined.split(" "), sJoined);
  }

  /** sTokens: s's unique tokens, sorted; sJoined: them joined by spaces. */
  score(sTokens, sJoined) {
    const ta = this.tokens;
    if (!ta.size || !sTokens.length) return 0;
    let inter = 0;
    for (const t of sTokens) if (ta.has(t)) inter++;
    if (inter === 0) {
      // no common token: the sorted differences are the whole token lists
      const lensum = this.joined.length + sJoined.length;
      return normDistance(lensum - 2 * this.p.lcs(sJoined), lensum);
    }
    const sSet = new Set(sTokens);
    const interTokens = sTokens.filter((t) => ta.has(t));
    const diffAB = this.sorted.filter((t) => !sSet.has(t));
    const diffBA = sTokens.filter((t) => !ta.has(t));
    if (!diffAB.length || !diffBA.length) return 100;
    const ab = diffAB.join(" ");
    const ba = diffBA.join(" ");
    const sectLen = interTokens.join(" ").length;
    const sectAB = sectLen + 1 + ab.length;
    const sectBA = sectLen + 1 + ba.length;
    const dist = ab.length + ba.length - 2 * pattern(ab).lcs(ba);
    const result = normDistance(dist, sectAB + sectBA);
    return Math.max(result, normDistance(1 + ab.length, sectLen + sectAB), normDistance(1 + ba.length, sectLen + sectBA));
  }
}

/** A string's unique tokens, sorted, and joined: what TokenSetQuery.score takes. */
export function tokenInfo(s) {
  const sorted = [...new Set(split(s))].sort(cmp);
  return [sorted, sorted.join(" ")];
}

/** fuzz.token_set_ratio */
export function tokenSetRatio(a, b) {
  const [t, j] = tokenInfo(b);
  return new TokenSetQuery(a).score(t, j);
}

/** fuzz.token_sort_ratio */
export function tokenSortRatio(a, b) {
  return ratio(split(a).sort(cmp).join(" "), split(b).sort(cmp).join(" "));
}

let scratch = new Int32Array(256);
function buffer(n) {
  if (scratch.length < n) scratch = new Int32Array(n * 2);
  return scratch;
}

/**
 * rapidfuzz _partial_ratio_impl(s1, s2) with s1 the shorter: the best similarity (0..1) of
 * s1 against the prefixes s2[:L] (L < len1), the full-length windows and the suffixes of s2.
 * With cutoffSim, stops looking once the result provably can't reach it (returns less).
 */
function partialImpl(s1, s2, cutoffSim, p1, p1r) {
  const m = s1.length;
  const n = s2.length;
  if (m === 0) return 0;
  let best = 0;
  const buf = buffer(m);
  // prefixes s2[:L], L = 1 .. m-1
  if (m > 1) {
    p1.running(s2, 0, m - 1, 1, buf);
    for (let k = 0; k < m - 1; k++) {
      const r = sim(buf[k], m + k + 1);
      if (r > best) best = r;
    }
  }
  // suffixes s2[i:], i = n-1 down to n-m (lengths 1 .. m): LCS(s1, s2[i:]) is the LCS of
  // the reversed strings, so one backward pass with the reversed pattern gives them all
  p1r.running(s2, n - 1, m, -1, buf);
  for (let k = 0; k < m; k++) {
    const r = sim(buf[k], m + k + 1);
    if (r > best) best = r;
  }
  if (best === 1) return 1;
  // full windows s2[i:i+m], i = 0 .. n-m-1, by bisection
  const count = n - m;
  if (count <= 0) return best;
  const full = (i) => p1.lcs(s2, i, i + m);
  const need = () => Math.max(best, cutoffSim);
  const stack = [];
  const l0 = full(0);
  if (sim(l0, 2 * m) > best) best = sim(l0, 2 * m);
  if (count > 1) {
    const l1 = full(count - 1);
    if (sim(l1, 2 * m) > best) best = sim(l1, 2 * m);
    stack.push(0, l0, count - 1, l1);
  }
  while (stack.length && best < 1) {
    const lb = stack.pop();
    const b = stack.pop();
    const la = stack.pop();
    const a = stack.pop();
    if (b - a <= 1) continue;
    const reach = Math.min(m, Math.floor((la + lb + (b - a)) / 2));
    if (sim(reach, 2 * m) <= need()) continue;
    const mid = (a + b) >>> 1;
    const lm = full(mid);
    const r = sim(lm, 2 * m);
    if (r > best) best = r;
    stack.push(a, la, mid, lm, mid, lm, b, lb);
  }
  return best;
}

/** A string's patterns for partial_ratio (forward and reversed). */
export class Needle {
  constructor(s) {
    this.s = s;
    this.p = new Pattern(s);
    this.pr = new Pattern(reversed(s));
  }
}

const needles = new Map();
function needle(s) {
  let nd = needles.get(s);
  if (!nd) {
    if (needles.size >= 256) needles.clear();
    needles.set(s, (nd = new Needle(s)));
  }
  return nd;
}

/**
 * fuzz.partial_ratio(a, b). na/nb: Needle objects for a/b when the caller has them (a needle
 * is only needed for the shorter string). With `cutoff`, a result below it may be an
 * underestimate (the search stops once the cutoff is out of reach).
 */
export function partialRatio(a, b, cutoff = 0, na = null, nb = null) {
  if (!a.length && !b.length) return 100;
  const aShort = a.length <= b.length;
  const [shorter, longer] = aShort ? [a, b] : [b, a];
  const ns = (aShort ? na : nb) || needle(shorter);
  const c = cutoff / 100;
  const r = partialImpl(shorter, longer, c, ns.p, ns.pr);
  let score = r === 1 ? 100 : r * 100;
  if (score !== 100 && a.length === b.length) {
    const nl = (aShort ? nb : na) || needle(longer);
    const r2 = partialImpl(longer, shorter, Math.max(c, r), nl.p, nl.pr);
    const score2 = r2 === 1 ? 100 : r2 * 100;
    if (score2 > score) score = score2;
  }
  return score;
}

/** fuzz.partial_token_ratio */
function partialTokenRatio(a, b) {
  const sa = split(a);
  const sb = split(b);
  const ta = new Set(sa);
  const tb = new Set(sb);
  if (!ta.size || !tb.size) return 0;
  for (const t of ta) if (tb.has(t)) return 100;
  const diffAB = [...ta].filter((t) => !tb.has(t));
  const diffBA = [...tb].filter((t) => !ta.has(t));
  const result = partialRatio(sa.sort(cmp).join(" "), sb.sort(cmp).join(" "));
  if (sa.length === diffAB.length && sb.length === diffBA.length) return result;
  return Math.max(result, partialRatio(diffAB.sort(cmp).join(" "), diffBA.sort(cmp).join(" ")));
}

/** fuzz.WRatio(a, b) (no processor). na/nb: Needle objects for a/b, if the caller has them. */
export function wRatio(a, b, na = null, nb = null) {
  if (!a || !b) return 0;
  const UNBASE = 0.95;
  const lenRatio = a.length > b.length ? a.length / b.length : b.length / a.length;
  let end = ratio(a, b, na ? na.p : null);
  const spaced = /\s/.test(a) || /\s/.test(b);
  if (lenRatio < 1.5) {
    // token_ratio = max(token_set_ratio, token_sort_ratio); for two single tokens both are
    // the plain ratio (or 100 when equal), which `end` already is
    if (!spaced) return a === b ? Math.max(end, 100 * UNBASE) : end;
    return Math.max(end, Math.max(tokenSetRatio(a, b), tokenSortRatio(a, b)) * UNBASE);
  }
  const PARTIAL = lenRatio <= 8 ? 0.9 : 0.6;
  const pr = partialRatio(a, b, 0, na, nb);
  end = Math.max(end, pr * PARTIAL);
  // partial_token_ratio of two single, different tokens is that same partial_ratio
  const ptr = spaced ? partialTokenRatio(a, b) : a === b ? 100 : pr;
  return Math.max(end, ptr * UNBASE * PARTIAL);
}

/**
 * process.extractOne(query, choices, scorer=fuzz.ratio) for many queries against the same
 * choices, when only a score of at least `cutoff` matters: extractOne(query) gives
 * [choice, score] of the first best choice, or null when none reaches the cutoff. Choices that
 * can't beat the best so far (or the cutoff), judged by length and character counts, are
 * skipped without computing their LCS, which changes nothing about which choice is first-best.
 */
export class RatioChoices {
  constructor(choices, cutoff = 0) {
    this.choices = choices;
    this.cutoff = cutoff - 1e-9;  // bounds use another formula: never skip on rounding noise
    this.counts = new Uint16Array(choices.length * 128);
    this.freq = new Float64Array(128);  // how common each character is among the choices
    choices.forEach((c, k) => {
      for (let i = 0; i < c.length; i++) {
        const ch = c.charCodeAt(i);
        if (ch < 128) {
          this.counts[k * 128 + ch]++;
          this.freq[ch]++;
        }
      }
    });
  }

  extractOne(query) {
    const { choices, counts, cutoff } = this;
    const ql = query.length;
    // the query's distinct ASCII characters and their counts; others are assumed to match
    const qCount = new Int32Array(128);
    let assumed = 0;
    for (let i = 0; i < ql; i++) {
      const ch = query.charCodeAt(i);
      if (ch < 128) qCount[ch]++;
      else assumed++;
    }
    // rarest first, so most choices are ruled out after a character or two
    const qChars = [];
    for (let ch = 0; ch < 128; ch++) if (qCount[ch]) qChars.push(ch);
    qChars.sort((a, b) => this.freq[a] - this.freq[b]);
    let asciiTotal = 0;
    for (const ch of qChars) asciiTotal += qCount[ch];
    const p = new Pattern(query);
    let best = null;
    let bestScore = -Infinity;
    for (let k = 0; k < choices.length; k++) {
      const c = choices[k];
      const lensum = ql + c.length;
      if (lensum) {
        const need = Math.max(cutoff, bestScore);
        const strict = bestScore >= cutoff;  // to replace the best, a choice must beat it
        const byLength = (200 * Math.min(ql, c.length)) / lensum;
        if (byLength < need || (strict && byLength <= bestScore)) continue;
        // characters in common bound the LCS: give up as soon as the rest can't make it
        const enough = (need * lensum) / 200;
        let common = assumed;
        let rest = asciiTotal;
        const base = k * 128;
        let out = false;
        for (let j = 0; j < qChars.length; j++) {
          const ch = qChars[j];
          const have = counts[base + ch];
          const q = qCount[ch];
          common += have < q ? have : q;
          rest -= q;
          if (common + rest < enough) {
            out = true;
            break;
          }
        }
        if (out) continue;
        const byChars = (200 * Math.min(common, ql, c.length)) / lensum;
        if (byChars < need || (strict && byChars <= bestScore)) continue;
      }
      const s = ratio(query, c, p);
      if (s > bestScore) {
        best = c;
        bestScore = s;
        if (s === 100) break;
      }
    }
    return best === null || bestScore < this.cutoff ? null : [best, bestScore];
  }
}

/** process.extractOne(query, choices, scorer=fuzz.ratio): [choice, score], or null. */
export function extractOneRatio(query, choices) {
  return choices.length ? new RatioChoices(choices, -Infinity).extractOne(query) : null;
}

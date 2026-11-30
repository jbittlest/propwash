/**
 * The chat model's knowledge tools on D1: ports of src/propwash/knowledge.py (the queries)
 * and the knowledge half of src/propwash/web/tools.py (argument checks, result shapes,
 * summaries and sources), so /api/tool returns what the server's ToolRegistry would.
 *
 * D1 differs from the local index in storage only (hosted/worker/export_d1.py): params has no
 * name index, so an exact name is looked up by primary key under its few possible spellings;
 * chunks is an external-content FTS5 table over chunk_docs; stats, setting names and the board
 * search corpus come packed in a few pw_meta rows. Work that would scan many rows in the
 * Worker (setting search, version diffs) is done in SQL, and the fuzzy matching (fuzz.js) is
 * organized to stay within a free-plan Worker's CPU budget.
 */

import { Needle, Pattern, RatioChoices, TokenSetQuery, partialRatio, wRatio } from "./fuzz.js";
import {
  OrderedObj, compareStr, compareVersions, cpLen, cpSlice, dictEntries, dumps, isDict, isEmpty, loadsOr, pyRepr, pyRound,
  pyStr, quote, thousands, truthy,
} from "./py.js";

export const FIRMWARES = ["betaflight", "inav", "ardupilot"];
const FW_LABEL = { betaflight: "Betaflight", inav: "iNav", ardupilot: "ArduPilot" };
const VEHICLES = ["Copter", "Plane", "Rover"];
const PARAM_COLS = ["firmware", "version", "vehicle", "name", "scope", "type", "default_value", "min", "max",
  "allowed", "units", "description", "condition", "source", "default_source", "extra"];
const STOPWORDS = new Set(`a an and are as at be but by can do does for from how i if in into is it its
me my of on or should so than that the their then there these this to too was what when where
which who why will with you your quad drone`.split(/\s+/));
const SYNONYMS = {
  elrs: ["expresslrs"], expresslrs: ["elrs"], bf: ["betaflight"], ap: ["ardupilot"],
  fc: ["flight controller"], vtx: ["video transmitter"], rx: ["receiver"],
  tx: ["transmitter"], esc: ["esc"], blheli: ["bluejay", "am32"], osd: ["osd"],
  propwash: ["prop wash"], failsafe: ["fail safe"], gps: ["gnss"], lipo: ["battery"],
  bidir: ["bidirectional"], ff: ["feedforward"], feedforward: ["feed forward"],
  whoop: ["tinywhoop", "tiny whoop"], dji: ["o3", "o4"], walksnail: ["avatar"],
};
export const MAX_TOOL_RESULT_CHARS = 40_000;
const VERSION_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;
const DOC_FIRMWARES = ["betaflight", "inav", "ardupilot", "elrs", "edgetx", "hdzero", "bluejay", "am32"];

export class ToolInputError extends Error {}

// ------------------------------------------------------------------ cached index facts

const INFO_TTL_MS = 5 * 60 * 1000;
const MISSING_TTL_MS = 15 * 1000;
let cachedInfo = null;
let cachedAt = 0;
let derived = null;  // per-export caches: names, board corpus

/** The packed 'info' row (stats, versions, repo map), or null when the index isn't imported. */
export async function getInfo(env) {
  const now = Date.now();
  if (cachedAt && now - cachedAt < (cachedInfo ? INFO_TTL_MS : MISSING_TTL_MS)) return cachedInfo;
  let info = null;
  try {
    const row = await env.DB.prepare("SELECT value FROM pw_meta WHERE key = 'info'").first();
    info = row ? JSON.parse(row.value) : null;
  } catch (e) {
    if (!/no such table/i.test(String(e?.message))) throw e;
  }
  if (!info || !derived || derived.exportedAt !== info.exported_at) derived = info ? { exportedAt: info.exported_at } : null;
  cachedInfo = info;
  cachedAt = now;
  return info;
}

export function indexReady(info) {
  return Boolean(info) && FIRMWARES.every((fw) => (info.firmwares?.[fw] || []).length > 0);
}

async function packed(env, prefix, count) {
  const keys = Array.from({ length: count }, (_, i) => `${prefix}${i}`);
  const { results } = await env.DB.prepare(`SELECT key, value FROM pw_meta WHERE key IN (${keys.map(() => "?").join(",")})`)
    .bind(...keys).all();
  const byKey = new Map(results.map((r) => [r.key, r.value]));
  if (byKey.size !== count) throw new Error(`packed data ${prefix}* is incomplete; re-run the D1 import`);
  return JSON.parse(keys.map((k) => byKey.get(k)).join(""));
}

/**
 * knowledge._names(firmware) (or all names for scope "*"), each with its sorted tokens as
 * token_set_ratio sees them, in the native order.
 */
async function names(env, info, scope) {
  derived.names ??= {};
  if (!derived.names[scope]) {
    const n = info.name_parts?.[scope] || 0;
    derived.names[scope] = n ? await packed(env, `names:${scope}:`, n) : { names: [], joined: [] };
  }
  return derived.names[scope];
}

/**
 * The board search corpus in rowid order: [rowid, firmware, name, norm(name), text], where
 * text is find_board's "name manufacturer summary", lowercased, plus per-board ASCII
 * character counts (one shared array) for a cheap upper bound on partial_ratio.
 */
async function boardCorpus(env, info) {
  if (derived.boards) return derived.boards;
  const rows = await packed(env, "boards:", info.board_parts || 0);
  const counts = new Uint16Array(rows.length * 128);
  derived.boards = rows.map(([rowid, firmware, name, nrm, text], k) => {
    const base = k * 128;
    for (let i = 0; i < text.length; i++) {
      const c = text.charCodeAt(i);
      if (c < 128) counts[base + c]++;
    }
    return { rowid, firmware, name, norm: nrm, text, base, normNeedle: null, textNeedle: null };
  });
  derived.boardCounts = counts;
  return derived.boards;
}

// SQLite's NOCASE folds ASCII letters only.
function asciiLower(s) {
  return s.replace(/[A-Z]+/g, (m) => m.toLowerCase());
}

function asciiUpper(s) {
  return s.replace(/[a-z]+/g, (m) => m.toUpperCase());
}

function norm(s) {
  return (s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
}

// ------------------------------------------------------------------ versions

function latestVersion(info, fw, vehicle = "") {
  const vs = info.vehicles?.[fw]?.[vehicle] || [];
  return vs.length ? vs[vs.length - 1] : null;
}

/** knowledge.normalize_version: '4.5' -> '4.5.5', '2025.12' -> '2025.12.5', '9' -> '9.1.0'. */
function normalizeVersion(info, fw, version) {
  if (!version) return null;
  const known = fw === "betaflight" ? info.bf_versions : fw === "inav" ? info.inav_versions : (info.firmwares?.[fw] || []);
  const v = version.trim().replace(/^[vV]+/, "");
  if (known.includes(v)) return v;
  let matches = known.filter((k) => k.startsWith(v + ".") || k === v);
  if (!matches.length && v.split(".").length >= 3) {
    // An unindexed patch release (4.5.1, 2025.12.2): the indexed release of the same line.
    const line = v.split(".").slice(0, 2).join(".");
    matches = known.filter((k) => k.startsWith(line + "."));
  }
  matches.sort(compareVersions);
  return matches.length ? matches[matches.length - 1] : v;
}

// ------------------------------------------------------------------ rows

/** knowledge._row: JSON columns parsed, empty values dropped. */
function rowOf(r) {
  const d = {};
  for (const [k, v0] of Object.entries(r)) {
    let v = v0;
    if ((k === "allowed" || k === "extra") && truthy(v)) v = loadsOr(v);
    if (!isEmpty(v)) d[k] = v;
  }
  return d;
}

/** knowledge._range */
function rangeOf(r) {
  const a = r.allowed;
  if (truthy(a) && Array.isArray(a)) return a.slice(0, 40).map(pyStr).join("|");
  if (truthy(a) && isDict(a)) return dictEntries(a).slice(0, 40).map(([k, v]) => `${k}=${pyStr(v)}`).join("; ");
  if (r.min !== undefined || r.max !== undefined) return `${r.min !== undefined ? pyStr(r.min) : "?"}..${r.max !== undefined ? pyStr(r.max) : "?"}`;
  return null;
}

function collapseHistory(history) {
  const out = [];
  for (const h of history) {
    const last = out[out.length - 1];
    if (last && last.vehicle === h.vehicle && last.default === h.default && last.range === h.range) {
      last.versions.push(h.version);
    } else {
      const { version, ...rest } = h;
      out.push({ ...rest, versions: [version] });
    }
  }
  return out;
}

// ------------------------------------------------------------------ settings

async function lookupSetting(env, info, name, firmware, version, vehicle) {
  name = name.trim();
  const firmwares = firmware ? [firmware] : FIRMWARES;
  const out = { query: name, results: [] };
  // name = ? COLLATE NOCASE: the index's names are all-lowercase or ALL-UPPERCASE except a few
  // listed at export, so these spellings are every name the comparison can match
  const lc = asciiLower(name);
  const mixed = info.mixed_case_names?.[lc] || [];
  const plan = [];
  for (const fw of firmwares) {
    const spellings = [...new Set([lc, asciiUpper(name), ...mixed.filter(([f]) => f === fw).map(([, n]) => n)])];
    const vehicles = Object.keys(info.vehicles?.[fw] || {});
    const veh = vehicle && fw === "ardupilot" ? vehicles.filter((v) => asciiLower(v) === asciiLower(vehicle)) : vehicles;
    const versions = [...new Set(veh.flatMap((v) => info.vehicles[fw][v]))];
    if (!veh.length || !versions.length) continue;
    const sql = `SELECT * FROM params WHERE firmware = ? AND version IN (${versions.map(() => "?").join(",")}) ` +
      `AND vehicle IN (${veh.map(() => "?").join(",")}) AND name IN (${spellings.map(() => "?").join(",")})`;
    plan.push([fw, env.DB.prepare(sql).bind(fw, ...versions, ...veh, ...spellings)]);
  }
  const found = plan.length ? await env.DB.batch(plan.map(([, st]) => st)) : [];
  plan.forEach(([fw], k) => {
    let rows = found[k].results.map(rowOf);
    if (!rows.length) return;
    // the index's own order (version, vehicle, name), then the stable sort knowledge.py does
    rows.sort((a, b) => compareStr(a.version, b.version) || compareStr(a.vehicle || "", b.vehicle || "") || compareStr(a.name, b.name));
    rows = stableSort(rows, (a, b) => compareStr(a.vehicle || "", b.vehicle || "") || compareVersions(a.version, b.version));
    const want = normalizeVersion(info, fw, version);
    let focus = want ? rows.filter((r) => r.version === want) : [];
    if (!focus.length) {
      const latest = rows[rows.length - 1].version;
      focus = rows.filter((r) => r.version === latest);
    }
    const history = rows.map((r) => ({
      version: r.version, ...(r.vehicle ? { vehicle: r.vehicle } : {}),
      default: r.default_value ?? null, range: rangeOf(r),
    }));
    const present = new Set(rows.map((r) => r.version));
    const allVersions = info.firmwares?.[fw] || [];
    out.results.push({
      firmware: fw, details: focus, history: collapseHistory(history),
      missing_in_versions: allVersions.filter((v) => !present.has(v)),
    });
  });
  if (!out.results.length) {
    out.not_found = true;
    out.did_you_mean = await suggestSettings(env, info, name, firmware);
  }
  return out;
}

function stableSort(arr, cmp) {
  return arr.map((v, i) => [v, i]).sort((a, b) => cmp(a[0], b[0]) || a[1] - b[1]).map(([v]) => v);
}

async function suggestSettings(env, info, name, firmware, limit = 8) {
  const { names: list, joined } = await names(env, info, firmware || "*");
  // fuzz sees each name as name.lower().replace("_", " "); names are ASCII, so lcsSpaced
  // does that mapping as it reads them (same length, no new strings)
  const q = name.toLowerCase().replaceAll("_", " ");
  const p = new Pattern(q);
  const tsq = new TokenSetQuery(q);
  const lower = name.toLowerCase();
  const sub = [];
  for (const nm of list) {
    if (sub.length >= limit) break;
    if (nm.toLowerCase().includes(lower)) sub.push(nm);
  }
  // knowledge.py sorts every (score, name) pair, highest first (ties: the later name), and
  // takes what `sub` doesn't already hold: the best limit + len(sub) pairs are enough
  const keep = limit + sub.length;
  const top = [];
  const qlen = q.length;
  for (let k = 0; k < list.length; k++) {
    const nm = list[k];
    const lensum = qlen + nm.length;
    const r = lensum ? (1 - (lensum - 2 * p.lcsSpaced(nm)) / lensum) * 100 : 100;
    const score = Math.max(r, tsq.scoreJoined(joined[k]) * 0.95);
    if (top.length === keep) {
      const last = top[keep - 1];
      if (score < last[0] || (score === last[0] && compareStr(nm, last[1]) <= 0)) continue;
    }
    let at = top.length;
    while (at > 0 && (top[at - 1][0] < score || (top[at - 1][0] === score && compareStr(top[at - 1][1], nm) < 0))) at--;
    top.splice(at, 0, [score, nm]);
    if (top.length > keep) top.pop();
  }
  const subSet = new Set(sub);
  return [...sub, ...top.map(([, nm]) => nm).filter((nm) => !subSet.has(nm))].slice(0, limit);
}

function words(query) {
  return (query.toLowerCase().match(/[a-z0-9]+/g) || []).filter((w) => !STOPWORDS.has(w));
}

async function searchSettings(env, info, query, firmware, version, limit = 15) {
  const ws = words(query);
  if (!ws.length) return [];
  // words are [a-z0-9]+, so they can sit in the SQL as literals (no bound-parameter limit)
  const inName = (w) => `instr(lower(name), '${w}') > 0`;
  const inDesc = (w) => `instr(lower(coalesce(description, '')), '${w}') > 0`;
  const score = ws.map((w) => `(CASE WHEN ${inName(w)} THEN 3 WHEN ${inDesc(w)} THEN 1 ELSE 0 END)`).join(" + ");
  const sql = "SELECT firmware, version, vehicle, name, default_value, min, max, allowed, description, " +
    `${score} AS score FROM params WHERE firmware = ? AND version = ? AND vehicle = ? ` +
    `AND (${inName(ws[0])} OR ${inDesc(ws[0])}) ORDER BY score DESC, name LIMIT ?`;
  const combos = [];
  for (const fw of firmware ? [firmware] : FIRMWARES) {
    for (const veh of fw !== "ardupilot" ? [""] : VEHICLES) {
      const v = normalizeVersion(info, fw, version) || latestVersion(info, fw, veh);
      if (v) combos.push([fw, v, veh]);
    }
  }
  if (!combos.length) return [];
  // Each combination's own top `limit` is enough: a row in the final list has fewer than
  // `limit` rows above it in its combination (each is a result or a duplicate of one).
  const res = await env.DB.batch(combos.map((c) => env.DB.prepare(sql).bind(...c, limit)));
  const results = [];
  res.forEach((r, ci) => r.results.forEach((row, ri) => results.push([row.score, ci, row.name, rowOf(row)])));
  // score desc, then the order knowledge.py visits rows in: firmware, vehicle, name
  results.sort((a, b) => b[0] - a[0] || a[1] - b[1] || compareStr(a[2], b[2]));
  const seen = new Set();
  const out = [];
  for (const [, , , r] of results) {
    const key = `${r.firmware}\u0000${r.name}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const o = {};
    for (const k of ["firmware", "version", "vehicle", "name", "default_value", "min", "max", "allowed", "description"]) {
      if (k in r && k !== "score") o[k] = r[k];
    }
    out.push(o);
    if (out.length >= limit) break;
  }
  return out;
}

/**
 * knowledge._range in SQL, for one side ("a"/"b") of the version pivot: D1's time doesn't
 * count toward the Worker's CPU, and big ArduPilot value lists needn't cross the wire. One
 * json_each pass over the first 40 entries (all _range uses; D1 counts each as a row read).
 * Exact for lists and dicts of strings and integers; anything else (floats, nested values,
 * booleans, null) gives EXOTIC, and that side is redone in JavaScript from the raw text.
 */
const EXOTIC = "\u0001";
function rangeSql(x) {
  const minmax = `CASE WHEN nullif(${x}_min, '') IS NOT NULL OR nullif(${x}_max, '') IS NOT NULL ` +
    `THEN coalesce(nullif(${x}_min, ''), '?') || '..' || coalesce(nullif(${x}_max, ''), '?') END`;
  return `CASE WHEN ${x}_allowed != '' AND json_valid(${x}_allowed) AND json_type(${x}_allowed) IN ('array', 'object') ` +
    `THEN (SELECT CASE WHEN count(*) = 0 THEN ${minmax} WHEN sum(type NOT IN ('text', 'integer')) > 0 THEN char(1) ` +
    `WHEN json_type(${x}_allowed) = 'array' THEN group_concat(value, '|') ELSE group_concat(key || '=' || value, '; ') END ` +
    `FROM (SELECT key, value, type FROM json_each(${x}_allowed) LIMIT 40)) ELSE ${minmax} END`;
}

async function compareVersionsTool(env, info, firmware, fromVersion, toVersion, nameFilter, vehicle) {
  const a = normalizeVersion(info, firmware, fromVersion);
  const b = normalizeVersion(info, firmware, toVersion);
  const veh = firmware === "ardupilot" ? vehicle : "";
  const f = nameFilter ? nameFilter.toLowerCase() : null;
  const side = (s, col) => `max(CASE WHEN version = ?${s} THEN ${col} END)`;
  const cols = ["default_value", "min", "max", "allowed"];
  // one pass over both versions: every name that was added, removed or differs in a column
  // compare_versions looks at (a superset of its changes; the exact test is below)
  const pivot = `SELECT name, max(version = ?2) AS in_a, max(version = ?3) AS in_b, ` +
    cols.map((c) => `${side(2, c)} AS a_${c}, ${side(3, c)} AS b_${c}`).join(", ") +
    ` FROM params WHERE firmware = ?1 AND version IN (?2, ?3) AND vehicle = ?4` +
    (f ? " AND instr(lower(name), ?5) > 0" : "") +
    " GROUP BY name HAVING NOT (in_a AND in_b" + cols.map((c) => ` AND a_${c} IS b_${c}`).join("") + ")";
  // _range depends on allowed, min and max only, so it can only differ where they do
  const ranged = "in_a AND in_b AND NOT (a_allowed IS b_allowed AND a_min IS b_min AND a_max IS b_max)";
  const sql = `SELECT name, in_a, in_b, a_default_value, b_default_value, ${ranged} AS ranged, ` +
    `CASE WHEN ${ranged} THEN ${rangeSql("a")} END AS a_range, CASE WHEN ${ranged} THEN ${rangeSql("b")} END AS b_range ` +
    `FROM (${pivot})`;
  const args = [firmware, a, b, veh, ...(f ? [f] : [])];
  const { results } = await env.DB.prepare(sql).bind(...args).all();
  const added = [];
  const removed = [];
  const changed = [];
  const both = [];
  for (const row of results) {
    if (f && !row.name.toLowerCase().includes(f)) continue;
    if (row.in_a && !row.in_b) removed.push(row.name);
    else if (row.in_b && !row.in_a) added.push(row.name);
    else if (row.in_a && row.in_b) both.push(row);
  }
  // the rare value lists SQL can't print as Python does: their raw rows, by primary key
  const exotic = both.filter((r) => r.a_range === EXOTIC || r.b_range === EXOTIC).map((r) => r.name);
  const raw = new Map();
  for (let i = 0; i < exotic.length; i += 90) {
    const part = exotic.slice(i, i + 90);
    const { results: rows } = await env.DB.prepare("SELECT version, name, allowed, min, max FROM params " +
      `WHERE firmware = ? AND version IN (?, ?) AND vehicle = ? AND name IN (${part.map(() => "?").join(",")})`)
      .bind(firmware, a, b, veh, ...part).all();
    for (const r of rows) raw.set(`${r.version === a ? "a" : "b"}\u0000${r.name}`, r);
  }
  const rangeFor = (row, s) => {
    const v = row[`${s}_range`];
    if (v !== EXOTIC) return v ?? null;
    const r = raw.get(`${s}\u0000${row.name}`) || {};
    return rangeOf(rowOf({ min: r.min ?? null, max: r.max ?? null, allowed: r.allowed ?? null }));
  };
  both.sort((x, y) => compareStr(x.name, y.name));
  for (const row of both) {
    const diffs = {};
    const da = row.a_default_value === "" ? null : row.a_default_value;  // _row drops "" like None
    const db = row.b_default_value === "" ? null : row.b_default_value;
    if (da !== db) diffs.default = [da, db];
    if (row.ranged) {
      const ro = rangeFor(row, "a");
      const rn = rangeFor(row, "b");
      if (ro !== rn) diffs.range = [ro, rn];
    }
    if (Object.keys(diffs).length) changed.push({ name: row.name, ...diffs });
  }
  removed.sort(compareStr);
  added.sort(compareStr);
  // _rename_guesses: process.extractOne(r, added, scorer=fuzz.ratio), kept when >= 80
  const renamed = [];
  const choices = added.length ? new RatioChoices(added, 80) : null;
  for (const r of removed) {
    const hit = choices ? choices.extractOne(r) : null;
    if (hit && hit[1] >= 80) renamed.push([r, hit[0]]);
  }
  return { firmware, from: a, to: b, added, removed, changed, renamed_guesses: renamed };
}

// ------------------------------------------------------------------ full text

function ftsTerm(t) {
  return '"' + t.split(/[_.\-\s]/).filter(Boolean).join(" ") + '"';
}

function ftsQuery(text, mode) {
  const groups = [];
  for (const tok of text.match(/[A-Za-z0-9_.\-]+/g) || []) {
    const t = tok.replace(/^[.\-]+|[.\-]+$/g, "").toLowerCase();
    if (!t || STOPWORDS.has(t)) continue;
    const alts = [ftsTerm(t), ...(SYNONYMS[t] || []).filter((s) => s !== t).map(ftsTerm)];
    groups.push(alts.length === 1 ? alts[0] : "(" + alts.join(" OR ") + ")");
  }
  return groups.join(` ${mode} `);
}

const FTS_ERROR = /fts5|SQLITE_ERROR|syntax error|malformed MATCH|no such column/i;

async function searchChunks(env, query, { kinds = null, firmware = null, since = null, limit = 8, excludeKinds = null,
  excerptChars = 1500 } = {}) {
  const where = ["chunks MATCH ?"];
  const args = [];
  if (kinds?.length) {
    where.push(`kind IN (${kinds.map(() => "?").join(",")})`);
    args.push(...kinds);
  }
  if (excludeKinds?.length) {
    where.push(`kind NOT IN (${excludeKinds.map(() => "?").join(",")})`);
    args.push(...excludeKinds);
  }
  if (firmware) {
    where.push("firmware = ?");
    args.push(firmware);
  }
  if (since) {
    where.push("date >= ?");
    args.push(since);
  }
  // Rank and limit inside the full-text index, then read the text of those rows only.
  const sql = "SELECT d.id, d.title, d.section, d.kind, d.firmware, d.version, d.date, d.url, d.body, t.rank " +
    "FROM (SELECT rowid AS id, bm25(chunks, 8.0, 3.0, 1.0) AS rank FROM chunks " +
    `WHERE ${where.join(" AND ")} ORDER BY rank LIMIT ?) AS t JOIN chunk_docs AS d ON d.id = t.id`;
  const rows = [];
  const seen = new Set();
  for (const mode of ["AND", "OR"]) {
    const q = ftsQuery(query, mode);
    if (!q) return [];
    let batch = [];
    try {
      batch = stableSort((await env.DB.prepare(sql).bind(q, ...args, limit).all()).results, (x, y) => x.rank - y.rank);
    } catch (e) {
      if (!FTS_ERROR.test(String(e?.message))) throw e;
    }
    for (const r of batch) {
      const key = dumps([r.url, r.section, cpSlice(r.body || "", 80)]);
      if (!seen.has(key) && rows.length < limit) {
        seen.add(key);
        rows.push(r);
      }
    }
    if (rows.length >= limit) break;
  }
  return rows.map((r) => {
    const d = {};
    for (const k of ["title", "section", "kind", "firmware", "version", "date", "url"]) if (truthy(r[k])) d[k] = r[k];
    d.excerpt = cpSlice(r.body || "", excerptChars);  // transcripts (snippets) aren't in the hosted index
    return d;
  });
}

// ------------------------------------------------------------------ boards

async function findBoard(env, info, query, firmware, limit = 10) {
  let corpus = await boardCorpus(env, info);
  if (firmware) corpus = corpus.filter((b) => b.firmware === firmware).sort((x, y) => compareStr(x.name, y.name));
  if (!corpus.length) return [];
  const target = norm(query);
  const ql = query.toLowerCase();
  const nt = new Needle(target);
  const nq = new Needle(ql);
  const qCounts = new Map();
  for (let i = 0; i < ql.length; i++) qCounts.set(ql.charCodeAt(i), (qCounts.get(ql.charCodeAt(i)) || 0) + 1);
  const counts = derived.boardCounts;
  // partial_ratio <= 100 * 2M / (m + M), M the characters the two strings can have in common
  // and m the shorter length (characters outside ASCII are assumed to match)
  const bound = (b) => {
    let common = 0;
    for (const [c, k] of qCounts) common += c < 128 ? Math.min(k, counts[b.base + c]) : k;
    const m = Math.min(ql.length, b.text.length);
    common = Math.min(common, m);
    return common ? (100 * (2 * common)) / (m + common) : 0;
  };
  // knowledge.py scores every board, s = 100 for an exact name or
  // max(WRatio(target, name), partial_ratio(query, text) * 0.9), and keeps the best `limit`
  // by (s, index), highest first. The partial_ratio is the expensive part, so it is only
  // computed in full for boards whose upper bound can still make the cut.
  // a tighter bound, from the best window of the needle's length (prefix and suffix windows
  // lie inside one): common characters can only fall as the window shrinks
  const qAscii = new Int32Array(128);
  let qOther = false;
  for (let i = 0; i < ql.length; i++) {
    const c = ql.charCodeAt(i);
    if (c < 128) qAscii[c]++;
    else qOther = true;
  }
  const win = new Int32Array(128);
  const windowBound = (b) => {
    const t = b.text;
    const m = ql.length;
    if (qOther || t.length < m || m === 0) return bound(b);
    win.fill(0);
    let common = 0;
    let best = 0;
    for (let i = 0; i < t.length; i++) {
      const c = t.charCodeAt(i);
      if (c < 128) {
        if (win[c] < qAscii[c]) common++;
        win[c]++;
      }
      if (i >= m) {
        const d = t.charCodeAt(i - m);
        if (d < 128) {
          win[d]--;
          if (win[d] < qAscii[d]) common--;
        }
      }
      if (common > best) best = common;
    }
    return best ? (100 * (2 * best)) / (m + best) : 0;
  };
  const cands = corpus.map((b, i) => {
    if (b.norm === target) return { i, b, s: 100, ub: 100 };
    // a board's own needle is only used when its name is the shorter side of a partial match
    const nb = b.norm.length < target.length && target.length >= 1.5 * b.norm.length ? (b.normNeedle ??= new Needle(b.norm)) : null;
    const w = wRatio(target, b.norm, nt, nb);
    const ub = Math.max(w, bound(b) * 0.9);
    return { i, b, w, s: null, ub };
  });
  cands.sort((x, y) => y.ub - x.ub || y.i - x.i);
  const top = [];  // [s, i], best first
  const above = (s, i, k) => s > k[0] || (s === k[0] && i > k[1]);
  for (const c of cands) {
    const k = top.length === limit ? top[limit - 1] : null;
    if (k && !above(c.ub, c.i, k)) {
      if (c.ub < k[0]) break;  // sorted by bound: nothing later can make it either
      continue;
    }
    let s = c.s;
    if (s === null && k) {
      const ub = Math.max(c.w, windowBound(c.b) * 0.9);
      if (!above(ub, c.i, k)) continue;
    }
    if (s === null) {
      const cutoff = k ? Math.max(0, k[0] / 0.9 - 1e-9) : 0;
      const needleText = ql.length > c.b.text.length ? (c.b.textNeedle ??= new Needle(c.b.text)) : null;
      s = Math.max(c.w, partialRatio(ql, c.b.text, cutoff, nq, needleText) * 0.9);
    }
    if (k && !above(s, c.i, k)) continue;
    let at = top.length;
    while (at > 0 && above(s, c.i, top[at - 1])) at--;
    top.splice(at, 0, [s, c.i]);
    if (top.length > limit) top.pop();
  }
  const ids = top.map(([, i]) => corpus[i].rowid);
  const { results } = await env.DB.prepare(`SELECT rowid AS _rowid, * FROM boards WHERE rowid IN (${ids.map(() => "?").join(",")})`)
    .bind(...ids).all();
  const byId = new Map(results.map((r) => [r._rowid, r]));
  return top.map(([s, i]) => {
    const r = byId.get(corpus[i].rowid);
    const rec = {};
    for (const k of ["firmware", "name", "manufacturer", "mcu", "source"]) if (truthy(r[k])) rec[k] = r[k];
    for (const k of ["sensors", "features", "uarts"]) if (truthy(r[k])) rec[k] = loadsOr(r[k]);
    rec.details = r.details ? loadsOr(r.details) : new OrderedObj();
    rec.match_score = pyRound(s);
    return rec;
  });
}

// ------------------------------------------------------------------ links

function repoUrl(info, ref) {
  if (!ref) return null;
  if (ref.startsWith("https://") || ref.startsWith("http://")) return ref;
  const slash = ref.indexOf("/");
  const key = slash < 0 ? ref : ref.slice(0, slash);
  const rest = slash < 0 ? "" : ref.slice(slash + 1);
  const repo = info.repos?.[key];
  const m = rest ? /^(.+?)(?::(\d+))?$/.exec(rest) : null;
  if (!repo || !m) return null;
  return `https://github.com/${repo[0]}/blob/${repo[1]}/${quote(m[1])}` + (m[2] ? `#L${m[2]}` : "");
}

function source(title, url, kind) {
  return url && (url.startsWith("https://") || url.startsWith("http://")) ? [{ title, url, kind }] : [];
}

function chunkSources(rows) {
  const out = [];
  for (const r of rows) {
    let title = r.title || r.url || "";
    const section = r.section;
    if (section && section !== title && !title.endsWith(section)) title = `${title} - ${section.split(" > ").pop()}`;
    out.push(...source(title, r.url, r.kind || "doc"));
  }
  return out;
}

function plural(n, word) {
  return n === 1 ? `${n} ${word}` : `${n} ${word}${word.endsWith("ch") || word.endsWith("s") ? "es" : "s"}`;
}

// ------------------------------------------------------------------ input validation

const str = (description, extra = {}) => ({ type: "string", description, ...extra });
const int = (description, dflt, maximum) => ({ type: "integer", description, minimum: 1, maximum, default: dflt });
const FIRMWARE = str("betaflight, inav or ardupilot", { enum: FIRMWARES });
const VERSION = str("Firmware version", { pattern: VERSION_PATTERN });
const VEHICLE = str("ArduPilot vehicle", { enum: VEHICLES });
const SINCE = str("Only results dated on or after YYYY-MM-DD", { pattern: /^\p{Nd}{4}-\p{Nd}{2}-\p{Nd}{2}$/u });
const obj = (properties, required = []) => ({ properties, required });

const SCHEMAS = {
  setting: obj({ name: str("", { maxLength: 100 }), firmware: FIRMWARE, version: VERSION, vehicle: VEHICLE }, ["name"]),
  find_settings: obj({ query: str("", { maxLength: 300 }), firmware: FIRMWARE, version: VERSION, limit: int("", 15, 50) },
    ["query"]),
  version_changes: obj({ firmware: FIRMWARE, from_version: VERSION, to_version: VERSION,
    name_filter: str("", { maxLength: 100 }), vehicle: VEHICLE }, ["firmware", "from_version", "to_version"]),
  search_docs: obj({ query: str("", { maxLength: 500 }), firmware: str("", { enum: DOC_FIRMWARES }),
    kind: str("", { enum: ["doc", "wiki", "release", "logmessage", "board", "any"], default: "any" }),
    since: SINCE, limit: int("", 8, 20) }, ["query"]),
  search_presets: obj({ query: str("", { maxLength: 300 }), version: VERSION, limit: int("", 6, 10) }, ["query"]),
  board: obj({ query: str("", { maxLength: 100 }),
    firmware: str("", { enum: ["betaflight", "inav", "ardupilot", "elrs", "am32"] }), limit: int("", 5, 10) }, ["query"]),
  knowledge_status: obj({}),
};
export const TOOL_NAMES = Object.keys(SCHEMAS).sort();

const PY_WS = /^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/g;

/** tools.validate */
function validate(schema, args) {
  if (args === null || args === undefined) args = {};
  if (typeof args !== "object" || Array.isArray(args)) throw new ToolInputError("tool input must be a JSON object");
  const props = schema.properties;
  const required = new Set(schema.required);
  const unknown = Object.keys(args).filter((k) => !(k in props)).sort(compareStr);
  if (unknown.length) throw new ToolInputError(`unknown argument(s): ${unknown.join(", ")}`);
  const out = {};
  for (const [key, spec] of Object.entries(props)) {
    let v = args[key];
    if (typeof v === "string" && spec.type === "string") v = v.replace(PY_WS, "") || null;
    if (v === null || v === undefined) {
      if (required.has(key)) throw new ToolInputError(`missing required argument: ${key}`);
      if (spec.default !== undefined) out[key] = spec.default;
      continue;
    }
    if (spec.type === "string") {
      if (typeof v !== "string") throw new ToolInputError(`${key} must be a string`);
      const max = spec.maxLength ?? 20_000;
      if (cpLen(v) > max || v.includes("\u0000")) throw new ToolInputError(`${key} is too long (max ${max} characters)`);
      if (spec.enum && !spec.enum.includes(v)) throw new ToolInputError(`${key} must be one of: ${spec.enum.join(", ")}`);
      if (spec.pattern && !spec.pattern.test(v)) throw new ToolInputError(`${key} has an invalid format: ${pyRepr(cpSlice(v, 80))}`);
    } else if (spec.type === "integer") {
      if (typeof v === "string" && /^-?\d{1,9}$/.test(v.trim())) v = Number(v.trim());
      if (typeof v !== "number" || !Number.isInteger(v)) throw new ToolInputError(`${key} must be an integer`);
      if (spec.minimum !== undefined && v < spec.minimum) throw new ToolInputError(`${key} must be at least ${spec.minimum}`);
      if (spec.maximum !== undefined) v = Math.min(v, spec.maximum);
    }
    out[key] = v;
  }
  return out;
}

function safeVersion(v) {
  if (v !== null && v !== undefined && (v.includes("..") || !VERSION_PATTERN.test(v))) {
    throw new ToolInputError(`not a firmware version: ${pyRepr(cpSlice(v, 40))}`);
  }
  return v ?? null;
}

// ------------------------------------------------------------------ the tools

const TOOLS = {
  async setting(env, info, a) {
    const r = await lookupSetting(env, info, a.name, a.firmware, safeVersion(a.version), a.vehicle);
    if (r.not_found) {
      const dym = r.did_you_mean || [];
      return { data: r, summary: `${a.name}: not found` + (dym.length ? ` (did you mean ${dym.slice(0, 3).join(", ")}?)` : "") };
    }
    const sources = [];
    for (const res of r.results) {
      for (const d of res.details) {
        const url = repoUrl(info, d.source);
        if (url && url !== d.source) d.source_url = url;
      }
      const d0 = res.details[0];
      const ref = d0.source || "";
      const http = ref.startsWith("http");
      const title = http ? `${FW_LABEL[res.firmware] || res.firmware} parameter ${d0.name}`
        : `${ref.includes("/") ? ref.slice(ref.indexOf("/") + 1) : ref} (${res.firmware} ${d0.version})`;
      sources.push(...source(title, d0.source_url || repoUrl(info, ref), http ? "doc" : "source"));
    }
    const first = r.results[0];
    const d = first.details[0];
    let label = `${FW_LABEL[first.firmware] || first.firmware} ${d.version}`;
    if (d.vehicle) label += ` ${d.vehicle}`;
    const rng = rangeOf(d);
    let summary = d.default_value !== undefined ? `${label}: ${d.name} = ${d.default_value}`
      : `${label}: ${d.name} (no default in metadata)`;
    if (rng) summary += ` (${cpLen(rng) <= 60 ? rng : cpSlice(rng, 57) + "..."})`;
    if (r.results.length > 1) summary += ` (+${r.results.length - 1} more firmware)`;
    return { data: r, summary, sources };
  },

  async find_settings(env, info, a) {
    const rows = await searchSettings(env, info, a.query, a.firmware, safeVersion(a.version), a.limit);
    return { data: rows, summary: `${plural(rows.length, "setting")} matching '${a.query}'` };
  },

  async version_changes(env, info, a) {
    const fw = a.firmware;
    const vehicle = a.vehicle || (fw === "ardupilot" ? "Copter" : "");
    const r = await compareVersionsTool(env, info, fw, safeVersion(a.from_version), safeVersion(a.to_version),
      a.name_filter, vehicle);
    const n = [r.added.length, r.removed.length, r.changed.length];
    if (!n.some(Boolean)) r.note = "No differences found. If you expected some, check both versions exist (knowledge_status).";
    return { data: r, summary: `${FW_LABEL[fw]} ${r.from} -> ${r.to}: ${n[0]} added, ${n[1]} removed, ${n[2]} changed` };
  },

  async search_docs(env, info, a) {
    const kinds = a.kind === "any" ? null : [a.kind];
    const rows = await searchChunks(env, a.query, { kinds, firmware: a.firmware, since: a.since, limit: a.limit,
      excludeKinds: kinds ? null : ["transcript", "preset"] });
    return { data: rows, summary: plural(rows.length, "doc result"), sources: chunkSources(rows) };
  },

  async search_presets(env, info, a) {
    const v = safeVersion(a.version);
    const rows = await searchChunks(env, a.query + (v ? ` ${v}` : ""), { kinds: ["preset"], limit: a.limit, excerptChars: 3000 });
    return { data: rows, summary: plural(rows.length, "preset"), sources: chunkSources(rows) };
  },

  async board(env, info, a) {
    const rows = await findBoard(env, info, a.query, a.firmware, a.limit);
    for (const r of rows) {
      const url = repoUrl(info, r.source);
      if (url) r.source_url = url;
    }
    if (!rows.length) return { data: rows, summary: "no matching boards" };
    const top = rows[0];
    return { data: rows, summary: `${plural(rows.length, "board")}, best match ${top.name} (${top.firmware})`,
      sources: source(`${top.name} target (${top.firmware})`, top.source_url, "source") };
  },

  async knowledge_status(env, info) {
    const st = info.status || { settings: [], chunks: [], boards: {} };
    const s = { settings: st.settings, chunks: st.chunks.filter((c) => c.kind !== "transcript"), boards: st.boards };
    const nSet = s.settings.reduce((t, r) => t + r.count, 0);
    const nChunks = s.chunks.reduce((t, c) => t + c.count, 0);
    const nBoards = Object.values(s.boards).reduce((t, n) => t + n, 0);
    return { data: s, summary: `index: ${nSet} settings, ${nChunks} doc chunks, ${nBoards} boards` };
  },
};

function cap(text, limit = MAX_TOOL_RESULT_CHARS) {
  const len = cpLen(text);
  if (len <= limit) return text;
  const note = (a, b) => `\n[truncated: the result was ${thousands(a)} characters and this is the first ${thousands(b)}. ` +
    "Narrow the request (a filter, a smaller limit or line range) to see the rest.]";
  const keep = limit - note(len, limit).length;
  return cpSlice(text, keep) + note(len, keep);
}

function fail(message, summary) {
  return { content: cap(dumps({ error: message })), summary, is_error: true, sources: [] };
}

export function isTool(name) {
  return Object.prototype.hasOwnProperty.call(SCHEMAS, name);
}

/**
 * ToolRegistry.execute for one knowledge tool: never throws for bad input or a failing
 * query; those come back as is_error results the model can read and recover from.
 */
export async function runTool(env, name, input) {
  // PROPWASH_DEBUG_D1=1 (local .dev.vars only) reports the D1 rows a call read and wrote,
  // which is what the free plan's daily quotas count.
  const meter = env.PROPWASH_DEBUG_D1 === "1" ? { queries: 0, rows_read: 0, rows_written: 0 } : null;
  if (meter) env = { ...env, DB: meteredDB(env.DB, meter) };
  const result = await runToolInner(env, name, input);
  return meter ? { ...result, d1: meter } : result;
}

function meteredDB(db, meter) {
  const add = (r) => {
    meter.queries++;
    meter.rows_read += r?.meta?.rows_read || 0;
    meter.rows_written += r?.meta?.rows_written || 0;
    return r;
  };
  const wrap = (stmt) => ({
    raw: stmt,
    bind: (...a) => wrap(stmt.bind(...a)),
    all: async () => add(await stmt.all()),
    run: async () => add(await stmt.run()),
    first: async (col) => {
      const r = add(await stmt.all());
      const row = r.results[0] ?? null;
      return col === undefined || row === null ? row : row[col];
    },
  });
  return {
    prepare: (sql) => wrap(db.prepare(sql)),
    batch: async (stmts) => (await db.batch(stmts.map((s) => s.raw ?? s))).map(add),
  };
}

async function runToolInner(env, name, input) {
  let clean;
  let info;
  try {
    clean = validate(SCHEMAS[name], input);
    info = await getInfo(env);
    if (!indexReady(info)) throw new ToolInputError("the knowledge index isn't loaded on this server yet");
  } catch (e) {
    if (e instanceof ToolInputError) return fail(e.message, `${name}: ${e.message}`);
    return fail(`${e?.name || "Error"}: ${e?.message || e}`, `${name}: failed`);
  }
  try {
    const o = await TOOLS[name](env, info, clean);
    return { content: cap(dumps(o.data)), summary: o.summary, is_error: false, sources: o.sources || [] };
  } catch (e) {
    if (e instanceof ToolInputError) return fail(e.message, `${name}: ${e.message}`);
    console.warn(`tool ${name} failed: ${e?.name}`);
    return fail(`${e?.name || "Error"}: ${e?.message || e}`, `${name}: failed`);
  }
}

// Time the Worker's own JavaScript for each knowledge tool, without D1: the tools run in Node
// against a SQLite copy of the exported D1 database (node:sqlite), and the time spent inside
// SQLite is subtracted. The free plan allows ~10 ms of CPU per request, and D1 queries don't
// count toward it, so this is the number that matters.
//
//   node test/cpu-bench.mjs <exported.db> [--budget-ms 10]
//
// exported.db: the files in hosted/dist/d1 loaded into SQLite (test-local.sh builds it).

import { DatabaseSync } from "node:sqlite";

const dbPath = process.argv[2];
const budget = Number(process.argv[process.argv.indexOf("--budget-ms") + 1]) || 10;
if (!dbPath) {
  console.error("usage: node test/cpu-bench.mjs <exported.db> [--budget-ms 10]");
  process.exit(2);
}

let sqlMs = 0;
function d1(path) {
  const db = new DatabaseSync(path, { readOnly: true });
  const stmt = (sql, args = []) => ({
    raw: null,
    bind: (...a) => stmt(sql, a),
    all: async () => {
      const t = performance.now();
      const results = db.prepare(sql).all(...args);
      sqlMs += performance.now() - t;
      return { results, meta: {} };
    },
    first: async () => {
      const t = performance.now();
      const row = db.prepare(sql).get(...args) ?? null;
      sqlMs += performance.now() - t;
      return row;
    },
  });
  return { prepare: (sql) => stmt(sql), batch: async (list) => Promise.all(list.map((s) => s.all())) };
}

const { runTool } = await import(new URL("../src/knowledge.js", import.meta.url));
const env = { DB: d1(dbPath) };

const cases = [
  ["setting", { name: "dyn_notch_count" }],
  ["setting", { name: "dyn_notch_widht" }],
  ["setting", { name: "throttle_boost", firmware: "inav" }],
  ["setting", { name: "nav_rth_altitude", firmware: "inav", version: "9" }],
  ["find_settings", { query: "throttle boost" }],
  ["find_settings", { query: "rate rate profile", limit: 50 }],
  ["version_changes", { firmware: "ardupilot", from_version: "4.6", to_version: "4.7" }],
  ["version_changes", { firmware: "betaflight", from_version: "4.3", to_version: "2026.6" }],
  ["search_docs", { query: "rpm filter" }],
  ["search_docs", { query: "how do I set up gps rescue on my quad", limit: 20 }],
  ["search_presets", { query: "freestyle 5 inch filters" }],
  ["board", { query: "speedybee f405 v4" }],
  ["board", { query: "matek h743" }],
  ["board", { query: "f4", limit: 10 }],
  ["board", { query: "cube orange", firmware: "ardupilot" }],
  ["board", { query: "!!!" }],
  ["knowledge_status", {}],
  // stress cases: reported, not held to the budget (a board query is a name, not a sentence)
  ["board", { query: "a very long board name that nobody would ever type into a box", firmware: "betaflight" }, true],
  ["board", { query: "TBS Lucid H7 with an extra long description to see what happens", limit: 10 }, true],
];

let over = 0;
for (const warm of [false, true]) {
  console.log(warm ? "\nwarm isolate (caches filled):" : "cold isolate (first call loads the packed lookup data):");
  for (const [name, input, stress] of cases) {
    sqlMs = 0;
    const t = performance.now();
    const r = await runTool(env, name, input);
    const js = performance.now() - t - sqlMs;
    const counts = warm && !stress && js > budget;
    if (counts) over++;
    console.log(`  ${js.toFixed(2).padStart(7)} ms JS  ${sqlMs.toFixed(1).padStart(6)} ms SQL  ${name} ${JSON.stringify(input).slice(0, 60)}` +
      `  -> ${r.summary.slice(0, 50)}${counts ? "  OVER BUDGET" : stress ? "  (stress case)" : ""}`);
  }
}
console.log(over ? `\n${over} call(s) over ${budget} ms of JS on a warm isolate` : `\nall warm calls under ${budget} ms of JS`);
process.exit(over ? 1 : 0);

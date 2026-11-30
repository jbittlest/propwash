#!/usr/bin/env bash
# End-to-end test of the propwash-api Worker on this machine. Touches no Cloudflare account:
# `wrangler dev --local` with a local D1 imported from hosted/dist/d1, DUMMY secrets from
# .dev.vars, and ANTHROPIC_BASE_URL pointed at test/stub-anthropic.mjs.
#
#   hosted/worker/test-local.sh [--no-export] [--keep]
#
#   --no-export  reuse hosted/dist/d1 instead of re-running export_d1.py
#   --keep       leave the stub and wrangler dev running afterwards (ports 18799, 18787)
#
# Checks: CORS, every route and error code, the password lockout, request validation, the
# relay's headers/body/streaming, rate limits, /api/tool and /api/params against the server's
# own code (test/compare_tools.py), and the tools' CPU time (test/cpu-bench.mjs).
# Large state lives in $PROPWASH_HOSTED_CACHE (default ~/Library/Application Support/propwash/hosted-cache).
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
CACHE="${PROPWASH_HOSTED_CACHE:-$HOME/Library/Application Support/propwash/hosted-cache}"
STATE="$CACHE/wrangler-state"
D1="$REPO/hosted/dist/d1"
PY="$REPO/.venv/bin/python"
STUB_PORT=18799
DEV_PORT=18787
BASE="http://127.0.0.1:$DEV_PORT"
STUB="http://127.0.0.1:$STUB_PORT"
ALLOWED="https://jbittlest.github.io"
export WRANGLER_SEND_METRICS=false
WRANGLER=(npx -y wrangler@4)
MARKER="# propwash test-local: DUMMY values"
DUMMY_KEY="sk-ant-dummy-local-test-key-not-real"
PASSWORD="dummy-local-password"

EXPORT=1
KEEP=0
for a in "$@"; do
  case "$a" in
    --no-export) EXPORT=0 ;;
    --keep) KEEP=1 ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done
mkdir -p "$CACHE"
TMP="$(mktemp -d "$CACHE/run.XXXXXX")"
PIDS=()
cleanup() {
  if [ "$KEEP" = 0 ]; then
    for p in "${PIDS[@]:-}"; do [ -n "$p" ] && { kill "$p" && wait "$p"; } 2>/dev/null; done
    # wrangler dev leaves workerd children behind its npx wrapper
    pkill -f "wrangler.*dev.*--port $DEV_PORT" 2>/dev/null
    pkill -f "stub-anthropic.mjs $STUB_PORT" 2>/dev/null
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT

PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); echo "  ok    $1"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL  $1"; [ -n "${2:-}" ] && echo "        $2"; }

# ---------------------------------------------------------------- setup
cd "$HERE" || exit 1
if [ -f .dev.vars ] && ! grep -qF "$MARKER" .dev.vars; then
  echo "hosted/worker/.dev.vars exists and isn't this script's (no '$MARKER' line); move it aside first."
  exit 2
fi
cat > .dev.vars <<EOF
$MARKER (gitignored). Never put real credentials here.
ANTHROPIC_API_KEY="$DUMMY_KEY"
PROPWASH_SERVER_KEY_PASSWORD="$PASSWORD"
ANTHROPIC_BASE_URL="$STUB"
PROPWASH_DEBUG_D1="1"
EOF

if [ "$EXPORT" = 1 ] || [ ! -f "$D1/manifest.json" ]; then
  echo "== export"
  "$PY" "$HERE/export_d1.py" --out "$D1" || exit 1
fi

echo "== local D1 ($STATE)"
rm -rf "$STATE"
for f in "$D1"/0*.sql; do
  if ! "${WRANGLER[@]}" d1 execute propwash --local --persist-to "$STATE" --file "$f" > "$TMP/import.log" 2>&1; then
    echo "import of $(basename "$f") failed:"; tail -20 "$TMP/import.log"; exit 1
  fi
  echo "  imported $(basename "$f")"
done
# the same files in plain SQLite, for the CPU benchmark
"$PY" - "$D1" "$CACHE/exported.db" <<'EOF'
import sqlite3, sys
from pathlib import Path
d1, out = Path(sys.argv[1]), Path(sys.argv[2])
out.unlink(missing_ok=True)
con = sqlite3.connect(out)
for f in sorted(d1.glob("0*.sql")):
    con.executescript(f.read_text())
con.commit()
EOF

echo "== servers"
node "$HERE/test/stub-anthropic.mjs" "$STUB_PORT" > "$TMP/stub.log" 2>&1 &
PIDS+=($!)
"${WRANGLER[@]}" dev --local --ip 127.0.0.1 --port "$DEV_PORT" --persist-to "$STATE" \
  --show-interactive-dev-session=false > "$CACHE/wrangler-dev.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 90); do
  curl -s -o /dev/null "$BASE/api/health" && break
  sleep 1
done
curl -s -o /dev/null "$BASE/api/health" || { echo "wrangler dev didn't start:"; tail -30 "$CACHE/wrangler-dev.log"; exit 1; }

# ---------------------------------------------------------------- helpers
# req NAME IP [curl args...]: sets STATUS, BODY (file), HDRS (file)
N=0
req() {
  N=$((N + 1))
  BODY="$TMP/b$N"
  HDRS="$TMP/h$N"
  local ip="$1"
  shift
  STATUS=$(curl -s -o "$BODY" -D "$HDRS" -w "%{http_code}" -H "CF-Connecting-IP: $ip" "$@")
}
jq_() { "$PY" -c "import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))" "$BODY" "$1" 2>/dev/null; }
hdr() { grep -i "^$1:" "$HDRS" | head -1 | cut -d: -f2- | tr -d '\r' | sed 's/^ //'; }
expect() {  # expect LABEL STATUS [CODE]
  local code=""
  [ -n "${3:-}" ] && code=$(jq_ "d['error']['code']")
  if [ "$STATUS" = "$2" ] && { [ -z "${3:-}" ] || [ "$code" = "$3" ]; }; then ok "$1 -> $STATUS ${3:-}"
  else bad "$1" "wanted $2 ${3:-}, got $STATUS ${code} $(head -c 300 "$BODY")"; fi
}
msg() {  # a valid streamed Messages request, with overrides: msg '"model": "x"'
  local extra="${1:-}"
  echo "{\"model\": \"claude-opus-5-5\", \"max_tokens\": 1024, \"stream\": true, \"messages\": [{\"role\": \"user\", \"content\": \"hi\"}]${extra:+, $extra}}"
}
POSTJ=(-X POST -H "Content-Type: application/json")
PW=(-H "X-Propwash-Password: $PASSWORD")

echo "== health, config, routing"
req 203.0.113.1 "$BASE/api/health"
[ "$STATUS" = 200 ] && [ "$(jq_ "d['index_ready'] and d['hosted'] and d['settings'] > 30000")" = True ] \
  && ok "health: index_ready, hosted, $(jq_ "d['settings']") settings / $(jq_ "d['chunks']") chunks / $(jq_ "d['boards']") boards" \
  || bad "health" "$(cat "$BODY")"
req 203.0.113.1 "$BASE/api/config"
[ "$(jq_ "(d['key_mode'], d['server_key'], d['server_key_password_required'], d['access_token_required'], d['transcripts'], d['web_search'], d['models'], d['default_model'], d['max_upload_mb'], d['hosted'], sorted(d['firmwares']))")" \
  = "('server', True, True, False, False, True, ['claude-opus-5-5'], 'claude-opus-5-5', 64, True, ['ardupilot', 'betaflight', 'inav'])" ] \
  && ok "config shape" || bad "config shape" "$(cat "$BODY")"
req 203.0.113.1 "$BASE/api/nope"; expect "unknown route" 404 not_found
req 203.0.113.1 -X DELETE "$BASE/api/health"; expect "wrong method" 405 method_not_allowed

echo "== CORS"
req 203.0.113.2 -X OPTIONS -H "Origin: $ALLOWED" -H "Access-Control-Request-Method: POST" \
  -H "Access-Control-Request-Headers: content-type,x-propwash-password,anthropic-beta" "$BASE/api/messages"
[ "$STATUS" = 204 ] && [ "$(hdr Access-Control-Allow-Origin)" = "$ALLOWED" ] \
  && hdr Access-Control-Allow-Headers | grep -qi "x-propwash-password" && hdr Access-Control-Allow-Methods | grep -q POST \
  && ok "preflight from $ALLOWED -> 204 with allow headers" || bad "preflight allowed" "$STATUS $(cat "$HDRS")"
req 203.0.113.2 -X OPTIONS -H "Origin: https://evil.example" -H "Access-Control-Request-Method: POST" "$BASE/api/messages"
[ "$STATUS" = 403 ] && [ -z "$(hdr Access-Control-Allow-Origin)" ] && ok "preflight from another site -> 403, no ACAO" \
  || bad "preflight disallowed" "$STATUS $(cat "$HDRS")"
for o in "$ALLOWED" "http://localhost:8800" "http://127.0.0.1:8800"; do
  req 203.0.113.2 -H "Origin: $o" "$BASE/api/config"
  [ "$STATUS" = 200 ] && [ "$(hdr Access-Control-Allow-Origin)" = "$o" ] && ok "GET from $o gets ACAO" || bad "GET from $o" "$STATUS"
done
req 203.0.113.2 -H "Origin: https://jbittlest.github.io.evil.example" "$BASE/api/config"
[ "$STATUS" = 403 ] && [ -z "$(hdr Access-Control-Allow-Origin)" ] && [ "$(jq_ "d['error']['code']")" = cross_site ] \
  && ok "GET from a look-alike origin -> 403 cross_site, no ACAO" || bad "look-alike origin" "$STATUS"
req 203.0.113.2 "$BASE/api/config"
[ "$STATUS" = 200 ] && [ -z "$(hdr Access-Control-Allow-Origin)" ] && ok "no Origin (curl) -> 200, no ACAO" || bad "no origin" "$STATUS"

echo "== /api/messages: password"
req 203.0.113.10 "${POSTJ[@]}" -d "$(msg)" "$BASE/api/messages"; expect "no password" 401 password_required
req 203.0.113.10 "${POSTJ[@]}" -H "X-Propwash-Password: wrong-password" -d "$(msg)" "$BASE/api/messages"
expect "wrong password" 401 bad_password
for i in $(seq 1 9); do req 203.0.113.11 "${POSTJ[@]}" -H "X-Propwash-Password: guess-$i" -d "$(msg)" "$BASE/api/messages"; done
req 203.0.113.11 "${POSTJ[@]}" -H "X-Propwash-Password: guess-10" -d "$(msg)" "$BASE/api/messages"
expect "10th wrong password" 401 bad_password
req 203.0.113.11 "${POSTJ[@]}" -H "X-Propwash-Password: guess-11" -d "$(msg)" "$BASE/api/messages"
expect "11th attempt from the same address" 429 too_many_attempts
[ -n "$(hdr Retry-After)" ] && ok "  ... with Retry-After: $(hdr Retry-After)" || bad "too_many_attempts Retry-After"
req 203.0.113.11 "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"metadata": {"user_id": "stub-429"}')" "$BASE/api/messages"
expect "the RIGHT password while locked out (refused unchecked)" 429 too_many_attempts
for i in $(seq 1 10); do req 2001:db8:1:2::1 "${POSTJ[@]}" -H "X-Propwash-Password: v6-$i" -d "$(msg)" "$BASE/api/messages"; done
req 2001:db8:1:2:aaaa::ffff "${POSTJ[@]}" "${PW[@]}" -d "$(msg)" "$BASE/api/messages"
expect "another address in the same IPv6 /64" 429 too_many_attempts
req 2001:db8:1:3::1 "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"metadata": {"user_id": "stub-429"}')" "$BASE/api/messages"
[ "$STATUS" = 429 ] && [ -n "$(hdr X-Propwash-Upstream)" ] && ok "a different /64 is not locked out (reaches upstream)" \
  || bad "different /64" "$STATUS $(head -c 200 "$BODY")"

echo "== /api/messages: validation"
IP=198.51.100.200
req $IP -X POST -H "Content-Type: text/plain" "${PW[@]}" -d "$(msg)" "$BASE/api/messages"; expect "text/plain body" 415 unsupported_media_type
req $IP "${POSTJ[@]}" "${PW[@]}" -d "not json" "$BASE/api/messages"; expect "not JSON" 400 invalid_json
req $IP "${POSTJ[@]}" "${PW[@]}" -d '{"model": "claude-opus-5-5", "max_tokens": 10, "stream": true, "messages": []' "$BASE/api/messages"
expect "truncated JSON" 400 invalid_json
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg | sed 's/claude-opus-5-5/claude-fable-5-2/')" "$BASE/api/messages"
expect "model not in the allowlist" 400 model_not_allowed
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg | sed 's/"stream": true/"stream": false/')" "$BASE/api/messages"
expect "stream false" 400 invalid_request
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg | sed 's/"max_tokens": 1024/"max_tokens": 64001/')" "$BASE/api/messages"
expect "max_tokens 64001" 400 invalid_request
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"speed": "fast"')" "$BASE/api/messages"; expect "unrelayed field (speed)" 400 invalid_request
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"tools": [{"type": "code_execution_20260521", "name": "code_execution"}]')" "$BASE/api/messages"
expect "unrelayed tool type" 400 invalid_request
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"fallbacks": [{"model": "claude-fable-5-2"}]')" "$BASE/api/messages"
expect "fallback to a model off the list" 400 invalid_request
req $IP "${POSTJ[@]}" "${PW[@]}" -H "anthropic-beta: compact-2026-01-12" -d "$(msg)" "$BASE/api/messages"
expect "beta not on the allowlist" 400 invalid_request
head -c 4200000 /dev/zero | tr '\0' 'a' > "$TMP/big.txt"
req $IP "${POSTJ[@]}" "${PW[@]}" --data-binary @"$TMP/big.txt" "$BASE/api/messages"; expect "body over 4 MB" 413 too_large

echo "== /api/messages: relay"
TOOLS='"tools": [{"name": "setting", "description": "d", "input_schema": {"type": "object"}}, {"type": "web_search_20260209", "name": "web_search", "max_uses": 5}, {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 3}]'
BODYJ="$(msg "\"system\": \"be brief ✓\", \"thinking\": {\"type\": \"adaptive\", \"display\": \"summarized\"}, \"output_config\": {\"effort\": \"high\"}, \"cache_control\": {\"type\": \"ephemeral\"}, \"fallbacks\": \"default\", $TOOLS")"
printf '%s' "$BODYJ" > "$TMP/sent.json"
T=$(curl -s -o "$TMP/stream.txt" -D "$TMP/stream.h" -w "%{http_code} %{time_starttransfer} %{time_total}" -N \
  -H "CF-Connecting-IP: 198.51.100.201" -H "Origin: $ALLOWED" "${POSTJ[@]}" "${PW[@]}" \
  -H "anthropic-beta: server-side-fallback-2026-07-01" --data-binary @"$TMP/sent.json" "$BASE/api/messages")
read -r code first total <<< "$T"
[ "$code" = 200 ] && grep -qi "^content-type: text/event-stream" "$TMP/stream.h" && ok "streamed reply: 200 text/event-stream" \
  || bad "streamed reply" "$T $(cat "$TMP/stream.h")"
"$PY" -c "import sys; f,t=float(sys.argv[1]),float(sys.argv[2]); sys.exit(0 if f < 1.0 and t >= 1.5 else 1)" "$first" "$total" \
  && ok "  ... arrives progressively (first byte ${first}s, done ${total}s; the stub spaces 8 events 250 ms apart)" \
  || bad "streaming is buffered" "first byte $first, total $total"
[ "$(grep -c '^event: ' "$TMP/stream.txt")" = 8 ] && grep -q "message_stop" "$TMP/stream.txt" && ok "  ... all 8 SSE events, unchanged" \
  || bad "SSE events" "$(head -c 300 "$TMP/stream.txt")"
grep -qi "^access-control-allow-origin: $ALLOWED" "$TMP/stream.h" && ok "  ... with CORS headers" || bad "relay CORS" "$(cat "$TMP/stream.h")"
grep -qi "^request-id: req_stub200" "$TMP/stream.h" && ok "  ... and the upstream request-id" || bad "request-id"
curl -s "$STUB/__last" > "$TMP/last.json"
"$PY" - "$TMP/last.json" "$TMP/sent.json" "$DUMMY_KEY" "$PASSWORD" <<'EOF' && ok "upstream got: x-api-key (dummy), anthropic-version 2023-06-01, the beta, the body byte-for-byte, no password/origin" || bad "upstream request" "$(cat "$TMP/last.json" | head -c 600)"
import json, sys
last = json.load(open(sys.argv[1])); sent = open(sys.argv[2], "rb").read()
h = last["headers"]
assert h["x-api-key"] == sys.argv[3], "key"
assert h["anthropic-version"] == "2023-06-01", "version"
assert h.get("anthropic-beta") == "server-side-fallback-2026-07-01", "beta"
assert last["body"] == json.loads(sent) and last["bytes"] == len(sent), "body"
assert sys.argv[4] not in json.dumps(h) and "x-propwash-password" not in h and "origin" not in h, "leak"
EOF
req 198.51.100.202 "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"metadata": {"user_id": "stub-429"}')" "$BASE/api/messages"
[ "$STATUS" = 429 ] && [ "$(hdr Retry-After)" = 17 ] && [ "$(jq_ "d['error']['type']")" = rate_limit_error ] \
  && ok "upstream error passed through as-is (429, Retry-After 17, Anthropic's JSON)" || bad "upstream error" "$STATUS $(cat "$BODY")"
IP=198.51.100.203
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg | sed 's/claude-opus-5-5/claude-sonnet-5-5/')" "$BASE/api/messages"
expect "Sonnet refused (Opus only)" 400 model_not_allowed

echo "== rate limits (per address, per minute)"
IP=198.51.100.210
for i in $(seq 1 30); do req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"metadata": {"user_id": "stub-429"}')" "$BASE/api/messages"; done
req $IP "${POSTJ[@]}" "${PW[@]}" -d "$(msg '"metadata": {"user_id": "stub-429"}')" "$BASE/api/messages"
expect "31st model request in a minute" 429 rate_limited
IP=198.51.100.211
for i in $(seq 1 60); do req $IP "${POSTJ[@]}" -d '{"name": "knowledge_status", "input": {}}' "$BASE/api/tool"; done
[ "$STATUS" = 200 ] && ok "60 tool calls in a minute pass" || bad "60th tool call" "$STATUS"
req $IP "${POSTJ[@]}" -d '{"name": "knowledge_status", "input": {}}' "$BASE/api/tool"; expect "61st tool call in a minute" 429 rate_limited

echo "== /api/tool"
IP=198.51.100.220
req $IP "${POSTJ[@]}" -d '{"name": "firmware_grep", "input": {}}' "$BASE/api/tool"; expect "unknown tool" 400 unknown_tool
req $IP "${POSTJ[@]}" -d '{"input": {}}' "$BASE/api/tool"; expect "no tool name" 400 invalid_request
req $IP -X POST -H "Content-Type: text/plain" -d '{"name": "knowledge_status"}' "$BASE/api/tool"; expect "text/plain" 415 unsupported_media_type
req $IP "${POSTJ[@]}" -d '{"name": "setting", "input": {"name": "dyn_notch_count"}}' "$BASE/api/tool"
[ "$STATUS" = 200 ] && [ "$(jq_ "(d['is_error'], d['summary'], sorted(d))")" = "(False, 'Betaflight 2026.6.1: dyn_notch_count = 3 (0..7)', ['content', 'd1', 'is_error', 'sources', 'summary'])" ] \
  && ok "setting dyn_notch_count -> {content, summary, is_error, sources}" || bad "tool shape" "$(head -c 300 "$BODY")"
req $IP "${POSTJ[@]}" -d '{"name": "setting", "input": {"name": 5}}' "$BASE/api/tool"
[ "$STATUS" = 200 ] && [ "$(jq_ "(d['is_error'], d['summary'])")" = "(True, 'setting: name must be a string')" ] \
  && ok "bad tool input -> 200 with is_error (for the model to read)" || bad "bad input" "$(cat "$BODY")"

echo "== /api/params"
IP=198.51.100.230
req $IP "$BASE/api/params?firmware=emuflight&version=1.0"; expect "unknown firmware" 400 invalid_request
req $IP "$BASE/api/params?firmware=betaflight"; expect "no version" 400 invalid_request
req $IP "$BASE/api/params?firmware=betaflight&version=2.9"; expect "unknown version" 404 not_found
req $IP --compressed "$BASE/api/params?firmware=betaflight&version=4.5.5"
[ "$STATUS" = 200 ] && hdr Content-Encoding | grep -q gzip && [ "$(jq_ "(d['columns'][:4], len(d['rows']))")" = "(['firmware', 'version', 'vehicle', 'name'], 683)" ] \
  && ok "gzip'd for clients that accept it ($(wc -c < "$BODY" | tr -d ' ') bytes of JSON after decoding)" || bad "params gzip" "$STATUS $(cat "$HDRS")"
ETAG="$(hdr ETag)"
req $IP "$BASE/api/params?firmware=betaflight&version=4.5.5"
[ "$STATUS" = 200 ] && [ -z "$(hdr Content-Encoding)" ] && [ "$(jq_ "len(d['rows'])")" = 683 ] && ok "plain JSON for clients that don't" \
  || bad "params identity" "$STATUS $(cat "$HDRS")"
req $IP -H "If-None-Match: $ETAG" "$BASE/api/params?firmware=betaflight&version=4.5.5"
[ "$STATUS" = 304 ] && ok "If-None-Match -> 304" || bad "etag" "$STATUS"
req $IP "$BASE/api/params/versions"
[ "$(jq_ "d['ardupilot'][-2:]")" = "['4.6.3', '4.7.1']" ] && [ "$(jq_ "d['betaflight'][0]")" = 3.5.7 ] && ok "versions: $(cat "$BODY")" || bad "versions" "$(cat "$BODY")"

echo "== tools vs the server's own code"
if "$PY" "$HERE/test/compare_tools.py" --worker "$BASE" > "$TMP/compare.txt" 2>&1; then
  ok "compare_tools.py: $(tail -1 "$TMP/compare.txt")"
else
  bad "compare_tools.py" "$(grep -E 'DIFF|Error|error' "$TMP/compare.txt" | head -20)"
fi
grep "^D1 rows read" "$TMP/compare.txt" | sed 's/^/        /'

echo "== CPU (the tools' own JavaScript, warm isolate, budget 10 ms)"
if node "$HERE/test/cpu-bench.mjs" "$CACHE/exported.db" --budget-ms 10 > "$TMP/cpu.txt" 2>&1; then
  ok "cpu-bench: $(tail -1 "$TMP/cpu.txt")"
else
  bad "cpu-bench" "$(grep -E 'OVER|Error' "$TMP/cpu.txt" | head -10)"
fi

echo
echo "$PASS passed, $FAIL failed"
[ "$KEEP" = 1 ] && echo "servers left running: $BASE (wrangler dev), $STUB (stub)"
[ "$FAIL" = 0 ]

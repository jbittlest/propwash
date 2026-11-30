"""The propwash web app: static UI, JSON API, SSE chat (routes in docs/web-design.md).

Keys: the server's key comes from the environment. A user's key arrives only in the
X-Anthropic-Key header of /api/chat, lives in that request's client object, and is never
logged, echoed in an error, or written to disk. When PROPWASH_SERVER_KEY_PASSWORD is set,
chats on the server's key must carry it in X-Propwash-Password (pick_key has the whole
resolution); it is compared in constant time and, like the keys, never logged or echoed.

Requests that fail before the model is called (bad input, missing key, rate limit, index not
built) get an ordinary JSON error response; once the SSE stream has started, failures are
`error` events. While a long tool runs the stream carries `: keepalive` comment lines, which
SSE parsers ignore, so proxies don't cut an idle connection.

Cross-site requests: nothing here uses cookies, but a page on another site could still make
a visitor's browser post a chat (spending the server's key) or an upload, because text/plain
and multipart bodies need no CORS preflight. So JSON endpoints insist on application/json
(which does need one, and gets none), and browsers' Sec-Fetch-Site header must say the
request came from this origin.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import importlib.metadata
import ipaddress
import json
import logging
import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel, Field, ValidationError
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import paths
from ..fetch import AP_PARAM_VERSIONS, BF_VERSIONS, INAV_VERSIONS
from .agent import ClientFactory, Event, build_user_message, run_turn
from .config import RateLimit, Settings
from .tools import (
    FIRMWARES,
    MAX_CLI_BYTES,
    ToolInputError,
    ToolRegistry,
    TooManyLogs,
    Upload,
    Uploads,
    index_stats,
    is_file_id,
    sanitize_name,
    sniff_kind,
)

log = logging.getLogger("propwash.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
SECURITY_HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer"}
MAX_CHAT_BODY = 16 * 1024 * 1024
MAX_ANALYZE_BODY = MAX_CLI_BYTES * 2
# History resent on the server's key: every model call of a turn (up to 16) resends all of it,
# so its size multiplies the cost of each rate-limited message. ~500k tokens, half the context.
MAX_SERVER_HISTORY_BYTES = 2_000_000
# Wrong server-key passwords allowed per client address before every password it sends is
# refused for a while (right ones too, or the refusals would still tell a guesser when they
# hit), and from all addresses together before that happens to everyone. The total is what
# bounds someone with many addresses; its cost is that such a person can lock friends out of
# the key (not out of their own keys) for up to an hour, which beats a key open to guessing.
PASSWORD_ATTEMPTS = RateLimit(10, 3600)
PASSWORD_ATTEMPTS_TOTAL = RateLimit(200, 3600)
SNIFF_BYTES = 1024 * 1024
HEARTBEAT_S = 15.0
CLEANUP_INTERVAL_S = 600.0
INDEX_CACHE_S = 60.0
_KEY_RE = re.compile(r"[A-Za-z0-9_\-]{16,300}")  # fullmatch
_FALLBACK_FIRMWARES = {"betaflight": BF_VERSIONS, "inav": INAV_VERSIONS,
                       "ardupilot": sorted({v.removeprefix("stable-") for vs in AP_PARAM_VERSIONS.values() for v in vs})}
_NO_UI = ("<!doctype html><title>propwash</title><p>The web UI files are missing from "
          "<code>propwash/web/static</code>. The API is up: see <a href=\"/api/health\">/api/health</a>.</p>")

try:
    VERSION = importlib.metadata.version("propwash")
except importlib.metadata.PackageNotFoundError:
    VERSION = "0+unknown"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.headers, self.extra = status, code, message, headers, extra

    def response(self) -> JSONResponse:
        return JSONResponse({"error": {"code": self.code, "message": self.message, **self.extra}},
                            status_code=self.status, headers=self.headers)


class ChatAttachment(BaseModel):
    kind: str = Field(max_length=32)
    name: str = Field("", max_length=300)
    file_id: str | None = Field(None, max_length=64)
    text: str | None = None
    log_index: int | None = Field(None, ge=1, le=10_000)  # the log picked in a multi-log blackbox file


class ChatRequest(BaseModel):
    history: list[dict[str, Any]] = Field(default_factory=list)
    message: str = Field("", max_length=100_000)
    attachments: list[ChatAttachment] = Field(default_factory=list, max_length=10)
    context: dict[str, Any] | None = None
    model: str | None = Field(None, max_length=64)


class AnalyzeRequest(BaseModel):
    file_id: str | None = Field(None, max_length=64)
    text: str | None = None
    log_index: int | None = Field(None, ge=1, le=10_000)
    version: str | None = Field(None, max_length=32)


# ------------------------------------------------------------------ building blocks

class RateLimiter:
    """Sliding window per client key, in memory: one process, best effort.

    At most `max_keys` keys are kept, least recently hit evicted first, in O(1): with more
    addresses than that in play, some counts are forgotten early, which beats memory and a
    per-request rebuild that grow with the number of addresses someone can send from."""

    def __init__(self, limit: RateLimit, max_keys: int = 50_000):
        self.limit, self.max_keys = limit, max_keys
        self.hits: OrderedDict[str, deque[float]] = OrderedDict()  # least recently hit first

    def check(self, key: str, now: float | None = None) -> float | None:
        """Record a hit and return None, or return the seconds until one is allowed."""
        now = time.monotonic() if now is None else now
        if (wait := self.wait(key, now)) is not None:
            return wait
        self.hits.setdefault(key, deque()).append(now)
        self.hits.move_to_end(key)
        while len(self.hits) > self.max_keys:
            self.hits.popitem(last=False)
        return None

    def wait(self, key: str, now: float | None = None) -> float | None:
        """The seconds until `key` may have another hit, or None; records nothing (so a key
        that is only ever asked about takes no memory)."""
        now = time.monotonic() if now is None else now
        q = self.hits.get(key)
        while q and q[0] <= now - self.limit.window_s:
            q.popleft()
        if q and len(q) >= self.limit.count:
            return self.limit.window_s - (now - q[0])
        return None


class IndexInfo:
    """index_stats() cached briefly: health checks shouldn't hit SQLite on every poll, and a
    freshly built index should show up without a restart."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._stats, self._at = index_stats(db_path), time.monotonic()

    def get(self) -> dict[str, Any]:
        if time.monotonic() - self._at > INDEX_CACHE_S:
            self._stats, self._at = index_stats(self.db_path), time.monotonic()
        return self._stats

    def ready(self) -> bool:
        return bool(self.get()["index_ready"])


class SecurityMiddleware:
    """Security headers on every response; for /api/*, the cross-site check and the access token.

    Exempt from the token: /api/health (for load balancers) and GET plot images. An <img> tag
    can't send an Authorization header, and plot URLs are capabilities anyway: they contain the
    upload's 128-bit random file_id."""

    def __init__(self, app: ASGIApp, token: str | None):
        self.app, self.token = app, token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS.items():
                    headers[k] = v
            await send(message)

        error = None
        if self._cross_site(scope):
            error = ApiError(403, "cross_site", "This API only accepts requests from its own pages.")
        elif self.token and self._needs_token(scope) and not self._authorized(scope):
            error = ApiError(401, "unauthorized", "This server needs an access token. Enter it in Settings.",
                             headers={"WWW-Authenticate": "Bearer"})
        if error:
            await error.response()(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _cross_site(scope: Scope) -> bool:
        """A state-changing /api/ call that a browser says came from another site (or a
        sibling subdomain). Clients that send no Sec-Fetch-Site (curl, scripts, old browsers)
        aren't riding on a visitor's browser and pass; JSON endpoints also need
        application/json, which a cross-site page can't send without a preflight."""
        if not scope["path"].startswith("/api/") or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return False
        site = dict(scope["headers"]).get(b"sec-fetch-site")
        return site is not None and site.lower() not in (b"same-origin", b"none")

    @staticmethod
    def _needs_token(scope: Scope) -> bool:
        path: str = scope["path"]
        if not path.startswith("/api/") or path == "/api/health":
            return False
        return not (scope["method"] in ("GET", "HEAD") and re.fullmatch(r"/api/files/[^/]+/plots/[^/]+", path))

    def _authorized(self, scope: Scope) -> bool:
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, given = auth.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(), self.token.encode())


class CachedStatic(StaticFiles):
    """The UI's files, revalidated on every load (no-cache; the ETag makes it a 304). With no
    build step the file names carry no content hash, so a long max-age would keep an old
    app.js running against a new api.js or backend for a day after an upgrade."""

    async def check_config(self) -> None:
        if self.directory is not None and not Path(self.directory).is_dir():
            raise StarletteHTTPException(404)  # UI files not installed: a 404, not a 500
        await super().check_config()

    async def get_response(self, path: str, scope: Scope) -> Response:
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def client_ip(request: Request, trusted_hops: int) -> str:
    """The peer address, or with N trusted proxies the Nth X-Forwarded-For entry from the right:
    each proxy appends the address it saw, and entries further left are client-supplied.

    Every X-Forwarded-For line counts, in order: some proxies (HAProxy's `option forwardfor`)
    add a line of their own rather than extending the client's, and reading only the first
    line would then trust the client's. The peer is the socket's own: `propwash serve` turns
    off uvicorn's proxy headers, which would put X-Forwarded-For there for anything that
    connects from 127.0.0.1."""
    peer = request.client.host if request.client else "unknown"
    if trusted_hops <= 0:
        return peer
    hops = [h.strip() for line in request.headers.getlist("x-forwarded-for") for h in line.split(",") if h.strip()]
    return hops[-trusted_hops] if len(hops) >= trusted_hops else (hops[0] if hops else peer)


def address_bucket(ip: str) -> str:
    """What the per-address limits count `ip` as: an IPv4 address as itself, an IPv6 address as
    its /64. One IPv6 host is normally given a whole /64, so counting single addresses would
    hand anyone 2^64 fresh ones; a /64 is the nearest thing to one IPv4 address (a household
    behind NAT shares either). Anything unparsable counts as itself."""
    try:
        addr = ipaddress.ip_address(ip)
        if addr.version == 4:
            return str(addr)
        if addr.ipv4_mapped:  # ::ffff:192.0.2.1 from a dual-stack socket is that IPv4 client
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False))
    except ValueError:
        return ip


def _default_factory(settings: Settings) -> ClientFactory:
    shared: dict[str, Any] = {}

    def make(key: str | None) -> Any:
        if settings.fake_llm:
            from .fake import FakeAnthropic

            return FakeAnthropic(delay=0.015)
        import anthropic

        if key and key == settings.api_key:  # one pooled client for the server key
            if "server" not in shared:
                shared["server"] = anthropic.AsyncAnthropic(api_key=key)
            return shared["server"]
        return anthropic.AsyncAnthropic(api_key=key)

    return make


async def _read_json(request: Request, limit: int) -> Any:
    ctype, _ = parse_options_header(request.headers.get("content-type", ""))
    if ctype.lower() != b"application/json":  # see the module docstring: forces a CORS preflight
        raise ApiError(415, "unsupported_media_type", "Send the body as JSON with Content-Type: application/json.")
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise ApiError(413, "too_large", f"Request body is over {limit // (1024 * 1024)} MB.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise ApiError(413, "too_large", f"Request body is over {limit // (1024 * 1024)} MB.")
    try:
        return json.loads(body)
    except ValueError:
        raise ApiError(400, "invalid_json", "Request body must be JSON.") from None


def _validated(model: type[BaseModel], data: Any) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        err = e.errors()[0]
        where = ".".join(str(p) for p in err.get("loc", ()))
        raise ApiError(400, "invalid_request", f"{where}: {err.get('msg')}" if where else str(err.get("msg"))) from None


async def _receive_file(request: Request, dest: Path, cap: int) -> tuple[str, int, bytes]:
    """Stream the multipart field `file` straight to disk, stopping at `cap` bytes, so an
    oversized upload is refused without being buffered first. Returns (name, size, head)."""
    ctype, opts = parse_options_header(request.headers.get("content-type", ""))
    if ctype != b"multipart/form-data" or not opts.get(b"boundary"):
        raise ApiError(400, "invalid_upload", "Send the file as multipart/form-data in a field named 'file'.")
    st: dict[str, Any] = {"headers": {}, "field": b"", "value": b"", "fh": None, "name": None, "size": 0,
                          "head": bytearray(), "done": False, "too_big": False}
    part_path = dest / ".part"

    def on_part_begin() -> None:
        st["headers"] = {}

    def on_header_field(data: bytes, start: int, end: int) -> None:
        st["field"] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        st["value"] += data[start:end]

    def on_header_end() -> None:
        st["headers"][st["field"].lower()] = st["value"]
        st["field"], st["value"] = b"", b""

    def on_headers_finished() -> None:
        _, disp = parse_options_header(st["headers"].get(b"content-disposition", b""))
        if disp.get(b"name") == b"file" and b"filename" in disp and not st["done"]:
            st["name"] = sanitize_name(disp[b"filename"].decode("utf-8", "replace"), "upload.bin")
            st["fh"] = open(part_path, "wb")  # noqa: SIM115 - spans parser callbacks; closed in on_part_end/finally

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if st["fh"] is None or st["too_big"]:
            return
        chunk = data[start:end]
        st["size"] += len(chunk)
        if st["size"] > cap:
            st["too_big"] = True
            return
        st["fh"].write(chunk)
        if len(st["head"]) < SNIFF_BYTES:
            st["head"] += chunk[:SNIFF_BYTES - len(st["head"])]

    def on_part_end() -> None:
        if st["fh"] is not None:
            st["fh"].close()
            st["fh"], st["done"] = None, True

    parser = MultipartParser(opts[b"boundary"], {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data, "on_part_end": on_part_end})
    received = 0
    too_big = ApiError(413, "too_large", f"Uploads are limited to {cap // (1024 * 1024)} MB.")
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > cap + SNIFF_BYTES:
                raise too_big
            parser.write(chunk)
            if st["too_big"]:
                raise too_big
        parser.finalize()
    except MultipartParseError:
        raise ApiError(400, "invalid_upload", "The multipart body could not be parsed.") from None
    finally:
        if st["fh"] is not None:
            st["fh"].close()
    if not st["done"] or not st["name"]:
        raise ApiError(400, "invalid_upload", "No file found: send it in a multipart field named 'file'.")
    part_path.rename(dest / st["name"])
    return st["name"], st["size"], bytes(st["head"])


async def _sse(events: AsyncIterator[Event]) -> AsyncIterator[bytes]:
    """Format events as SSE, with keepalive comments while nothing happens. The turn runs in
    its own task so a quiet stretch (a two-minute analyzer) doesn't block the heartbeat;
    closing the response (the browser left) cancels it, which closes the model stream."""
    queue: asyncio.Queue[Event | None] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for ev in events:
                await queue.put(ev)
        except Exception:  # run_turn reports its own failures as events; this guards against bugs
            log.exception("chat stream failed")
            await queue.put({"event": "error", "data": {"code": "internal", "message": "Something went wrong."}})
            await queue.put({"event": "done", "data": {}})
        finally:
            await queue.put(None)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                ev = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
            except TimeoutError:
                yield b": keepalive\n\n"
                continue
            if ev is None:
                break
            data = json.dumps(ev["data"], ensure_ascii=False, separators=(",", ":"))
            yield f"event: {ev['event']}\ndata: {data}\n\n".encode()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _cleanup_loop(uploads: Uploads, max_age_s: float) -> None:
    while True:
        try:
            if n := await asyncio.to_thread(uploads.cleanup, max_age_s):
                log.info("deleted %d expired upload(s)", n)
        except Exception:
            log.warning("upload cleanup failed", exc_info=True)
        await asyncio.sleep(min(CLEANUP_INTERVAL_S, max_age_s / 4))


# ------------------------------------------------------------------ the app

def create_app(settings: Settings | None = None, *, client_factory: ClientFactory | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    uploads = Uploads(settings.uploads_dir)
    index = IndexInfo(paths.DB_PATH)
    registry = ToolRegistry(settings, uploads, index_ready=index.ready,
                            transcripts_indexed=bool(index.get()["transcripts"]))
    limiter = RateLimiter(settings.rate_limit) if settings.rate_limit else None
    # uploads and analyses: in every key mode (they cost the server disk and CPU, not the model)
    upload_limiter, analyze_limiter = ((RateLimiter(settings.upload_rate_limit), RateLimiter(settings.upload_rate_limit))
                                       if settings.upload_rate_limit else (None, None))
    # Only wrong passwords are recorded, and a right one never clears them: behind a shared
    # address (NAT, a campus network) one person's success must not buy a guesser more tries.
    password_limiter, password_total = RateLimiter(PASSWORD_ATTEMPTS), RateLimiter(PASSWORD_ATTEMPTS_TOTAL)
    make_client = client_factory or _default_factory(settings)
    _warn_about_key_access(settings)

    def who(request: Request) -> str:
        """The bucket the per-address limits count this request in."""
        return address_bucket(client_ip(request, settings.trust_proxy))

    def throttle(lim: RateLimiter | None, request: Request, what: str, hint: str = "") -> None:
        if lim and (wait := lim.check(who(request))) is not None:
            retry = math.ceil(wait)
            raise ApiError(429, "rate_limited", f"Rate limit reached ({what}). Try again in {_duration(retry)}{hint}.",
                           headers={"Retry-After": str(retry)}, retry_after=retry)

    async def enforce_quota(*keep: str) -> None:
        await asyncio.to_thread(uploads.enforce_quota, settings.upload_quota_bytes, keep=keep)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_cleanup_loop(uploads, settings.upload_ttl_hours * 3600))
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(title="propwash", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.settings, app.state.uploads, app.state.registry = settings, uploads, registry
    app.state.index, app.state.limiter = index, limiter
    app.state.upload_limiter, app.state.analyze_limiter = upload_limiter, analyze_limiter
    app.state.password_limiter, app.state.password_total = password_limiter, password_total
    app.add_middleware(SecurityMiddleware, token=settings.access_token)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, e: ApiError) -> JSONResponse:
        return e.response()

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, e: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "http_error")
        return ApiError(e.status_code, code, str(e.detail)).response()

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, e: RequestValidationError) -> JSONResponse:
        return ApiError(400, "invalid_request", "Invalid request.").response()

    @app.get("/", include_in_schema=False)
    async def home() -> Response:
        page = STATIC_DIR / "index.html"
        if page.is_file():
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
        return HTMLResponse(_NO_UI, status_code=503, headers={"Cache-Control": "no-cache"})

    app.mount("/static", CachedStatic(directory=STATIC_DIR, check_dir=False), name="static")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        s = index.get()
        return {"ok": True, "index_ready": s["index_ready"], "settings": s["settings"], "boards": s["boards"],
                "chunks": s["chunks"], "version": VERSION}

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        known = index.get()["firmwares"]
        return {
            "key_mode": settings.key_mode,
            "server_key": settings.server_key and settings.key_mode != "byok",
            "models": list(settings.models),
            "default_model": settings.model,
            "web_search": settings.web_search,
            "transcripts": registry.transcripts,
            "max_upload_mb": settings.max_upload_mb,
            "access_token_required": bool(settings.access_token),
            "server_key_password_required": settings.server_key_password_required,
            "firmwares": {fw: known.get(fw) or _FALLBACK_FIRMWARES[fw] for fw in FIRMWARES},
        }

    @app.post("/api/upload")
    async def upload(request: Request) -> dict[str, Any]:
        cap = settings.max_upload_bytes
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > cap + SNIFF_BYTES:
            raise ApiError(413, "too_large", f"Uploads are limited to {settings.max_upload_mb} MB.")
        throttle(upload_limiter, request, f"{settings.upload_rate_limit} uploads per person")
        file_id, dest = uploads.reserve()
        try:
            name, size, head = await _receive_file(request, dest, cap)
            kind = sniff_kind(head)
            try:
                logs = await registry.blackbox_logs(dest / name) if kind == "blackbox" else None
            except TooManyLogs as e:
                raise ApiError(422, "too_many_logs", str(e)) from None
            up = uploads.commit(file_id, name, size, kind, logs)
        except BaseException:
            uploads.discard(file_id)
            raise
        await enforce_quota(file_id)
        return up.public()

    @app.post("/api/analyze")
    async def analyze(request: Request) -> Response:
        throttle(analyze_limiter, request, f"{settings.upload_rate_limit} analyses per person")
        body: AnalyzeRequest = _validated(AnalyzeRequest, await _read_json(request, MAX_ANALYZE_BODY))
        if bool(body.file_id) == bool(body.text):
            raise ApiError(400, "invalid_request", "Send either file_id or text.")
        if body.text is not None and len(body.text.encode()) > MAX_CLI_BYTES:
            raise ApiError(413, "too_large", f"CLI text is limited to {MAX_CLI_BYTES // 1_000_000} MB.")
        kind = "cli"
        if body.file_id:
            if not is_file_id(body.file_id):
                raise ApiError(400, "invalid_file_id", "file_id must be 32 lowercase hex characters.")
            up = uploads.get(body.file_id)
            if up is None:
                raise ApiError(404, "not_found", "No such upload (uploads expire).")
            kind = up.kind
        if kind == "cli" and not index.ready():
            raise ApiError(503, "index_missing", "CLI analysis needs the knowledge index, which isn't built on "
                                                 "this server yet (`propwash setup`).")
        try:
            o = await registry.analyze(file_id=body.file_id, text=body.text, log_index=body.log_index,
                                       version=body.version)
        except ToolInputError as e:
            raise ApiError(422, "unsupported_file", str(e)) from None
        data = registry.scrub(o.data)
        if o.error:
            extra = {"logs": data["logs"]} if isinstance(data, dict) and data.get("logs") else {}
            raise ApiError(422, "analysis_failed", str(data.get("error") if isinstance(data, dict) else data), **extra)
        return JSONResponse(data)

    @app.get("/api/files/{file_id}/plots/{name}")
    async def plot(file_id: str, name: str) -> FileResponse:
        path = uploads.plot_file(file_id, name)
        if path is None:
            raise ApiError(404, "not_found", "No such plot.")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/chat")
    async def chat(request: Request) -> StreamingResponse:
        body: ChatRequest = _validated(ChatRequest, await _read_json(request, MAX_CHAT_BODY))
        model = body.model or settings.model
        if model not in settings.models:
            raise ApiError(400, "model_not_allowed", f"{model} isn't offered here; choose one of "
                                                     f"{', '.join(settings.models)}.")
        if not index.ready():
            raise ApiError(503, "index_missing", "The knowledge index isn't built on this server yet, so chat is "
                                                 "unavailable. The operator needs to run `propwash setup`. Log and "
                                                 "diff analysis (Analyze) still work.")
        for i, m in enumerate(body.history):
            if m.get("role") not in ("user", "assistant") or not isinstance(m.get("content"), (str, list)) or (
                    i == 0 and m.get("role") != "user"):
                raise ApiError(400, "invalid_history", "history must be the API-format messages from earlier turns.")
        key, byok = pick_key(request)
        own_key = " or add your own API key in Settings" if settings.key_mode == "both" else ""
        if not byok and len(json.dumps(body.history, ensure_ascii=False).encode()) > MAX_SERVER_HISTORY_BYTES:
            raise ApiError(413, "history_too_long", "This conversation is too long to continue on this server's "
                                                    f"key. Start a new chat{own_key}.")
        files: list[dict[str, Any]] = []
        texts: list[ChatAttachment] = []
        for a in body.attachments:
            if a.kind == "cli_text":
                if a.text and a.text.strip():
                    if len(a.text.encode()) > MAX_CLI_BYTES:
                        raise ApiError(413, "too_large", f"CLI text is limited to {MAX_CLI_BYTES // 1_000_000} MB.")
                    texts.append(a)
            elif a.file_id:
                if not is_file_id(a.file_id):
                    raise ApiError(400, "invalid_file_id", "Attachment file_id must be 32 lowercase hex characters.")
                files.append(_attachment(a, uploads.get(a.file_id)))
        if not body.message.strip() and not files and not texts:
            raise ApiError(400, "empty_message", "Type a message or attach something.")
        if texts:  # they are stored like uploads
            throttle(upload_limiter, request, f"{settings.upload_rate_limit} uploads per person")
        if not byok:
            throttle(limiter, request, f"{settings.rate_limit} messages per person on this server's key", own_key)
        inline = []
        for a in texts:  # stored whole, so the model can pass a file_id instead of retyping the text
            text = a.text or ""
            up = await asyncio.to_thread(uploads.save_text, a.name or "fc-read.txt", text)
            inline.append({"name": a.name or "CLI text", "text": text, "file_id": up.file_id})
            files.append({"file_id": up.file_id, "name": a.name or "CLI text", "kind": "cli"})
        if inline:
            await enforce_quota(*(i["file_id"] for i in inline))
        user_message = build_user_message(body.message, files, body.context, inline)
        client = make_client(key)
        turn = run_turn(client, settings=settings, registry=registry, model=model, history=body.history,
                        user_message=user_message, byok=byok)

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in _sse(turn):
                    yield chunk
            finally:
                if byok and hasattr(client, "close"):
                    with contextlib.suppress(Exception):
                        await client.close()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def pick_key(request: Request) -> tuple[str | None, bool]:
        """(key for the client, whether it's the user's own). byok: the user's key, required.
        server: the server's key; a user key is ignored. both: the user's key if sent, else the
        server's. Using the server's key needs the password whenever one is set."""
        user_key = request.headers.get("x-anthropic-key", "").strip()
        if user_key and settings.key_mode in ("byok", "both"):
            if not _KEY_RE.fullmatch(user_key):
                raise ApiError(400, "invalid_api_key", "That doesn't look like an Anthropic API key.")
            return user_key, True
        if settings.key_mode == "byok":
            raise ApiError(401, "api_key_required", "This server doesn't provide a model key. Add your Anthropic "
                                                    "API key in Settings.")
        if settings.server_key_password_required:
            check_password(request)
        return settings.api_key, False

    def check_password(request: Request) -> None:
        """X-Propwash-Password against PROPWASH_SERVER_KEY_PASSWORD. A missing one is not a
        guess and costs nothing; a wrong one counts against the client's address and against
        the total. Once either is out of attempts, every password is refused unchecked."""
        both = settings.key_mode == "both"
        given = request.headers.get("x-propwash-password", "").strip()
        if not given:
            if both:
                raise ApiError(401, "key_or_password_required", "Add your own Anthropic API key, or enter the "
                                                                "host's password, in Settings.")
            raise ApiError(401, "password_required", "Chat on this server needs the host's password. Enter it in "
                                                     "Settings.")
        ip = who(request)
        own_key = " or add your own API key in Settings" if both else ""
        if (wait := password_limiter.wait(ip)) is not None:
            retry = math.ceil(wait)
            raise ApiError(429, "too_many_attempts", "Too many wrong passwords from your network. Try again in "
                                                     f"{_duration(retry)}{own_key}.",
                           headers={"Retry-After": str(retry)}, retry_after=retry)
        if (wait := password_total.wait("all")) is not None:
            retry = math.ceil(wait)
            raise ApiError(429, "too_many_attempts", "Too many wrong passwords have been tried here lately, so the "
                                                     "host's key is locked for everyone. Try again in "
                                                     f"{_duration(retry)}{own_key}.",
                           headers={"Retry-After": str(retry)}, retry_after=retry)
        if not hmac.compare_digest(given.encode("utf-8"), (settings.server_key_password or "").encode("utf-8")):
            password_limiter.check(ip)
            password_total.check("all")
            if password_total.wait("all") is not None:  # this miss used up the total: once per lockout
                log.warning("%d wrong PROPWASH_SERVER_KEY_PASSWORD guesses within %s: the server key now refuses "
                            "every password until the oldest expire. Someone may be guessing it. A restart clears "
                            "the counts; PROPWASH_ACCESS_TOKEN keeps people without it away from chat entirely.",
                            PASSWORD_ATTEMPTS_TOTAL.count, _duration(int(PASSWORD_ATTEMPTS_TOTAL.window_s)))
            raise ApiError(401, "bad_password", "That isn't the host's password. Check it in Settings.")

    return app


def _warn_about_key_access(settings: Settings) -> None:
    """Startup warnings about who can spend the server's key. They name variables, never values."""
    if settings.server_key_password and settings.key_mode == "byok":
        log.warning("PROPWASH_SERVER_KEY_PASSWORD is set but ignored: in PROPWASH_KEY_MODE=byok there is no "
                    "server key for it to unlock.")
    elif settings.key_mode == "both" and settings.api_key and not (settings.server_key_password
                                                                   or settings.access_token):
        log.warning("PROPWASH_KEY_MODE=both with no PROPWASH_SERVER_KEY_PASSWORD: anyone who can reach this "
                    "server can chat on its Anthropic key. Set PROPWASH_SERVER_KEY_PASSWORD (only people with "
                    "it use your key; others bring their own) or PROPWASH_ACCESS_TOKEN.")


def _duration(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} s"
    return f"{math.ceil(seconds / 60)} min"


def _attachment(a: ChatAttachment, up: Upload | None) -> dict[str, Any]:
    """An uploaded attachment for the context block, described from the server's own record
    (the client's name and kind are not trusted), with the log the pilot picked in a
    multi-log blackbox file."""
    if up is None:
        return {"file_id": a.file_id, "name": a.name or "file",
                "kind": "unavailable (expired; ask the pilot to attach it again)"}
    out: dict[str, Any] = {"file_id": up.file_id, "name": up.name, "kind": up.kind}
    if up.logs:
        out["log_count"] = len(up.logs)
    if a.log_index is not None and up.kind == "blackbox":
        if up.logs and a.log_index > len(up.logs):
            raise ApiError(400, "invalid_log_index", f"{up.name} holds {len(up.logs)} log(s), so there is no "
                                                     f"log {a.log_index}.")
        out["log_index"] = a.log_index
    return out


def __getattr__(name: str) -> Any:
    """`propwash.web.app:app` for uvicorn, built on first access, so importing create_app (tests,
    other entry points) doesn't also build an app from the environment."""
    if name == "app":
        globals()["app"] = application = create_app()
        return application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

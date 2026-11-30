"""Web app settings, read once from the environment (table in docs/web-design.md).

Bad values stop the app at startup with the variable's name in the message: a typo in
PROPWASH_RATE_LIMIT or PROPWASH_KEY_MODE should fail the deploy, not quietly fall back to
a default that changes who pays for the model.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .. import paths
from ..ingest.transcripts import ENABLE_VAR as TRANSCRIPTS_VAR
from ..ingest.transcripts import transcripts_enabled

KeyMode = Literal["server", "byok", "both"]
KEY_MODES: tuple[KeyMode, ...] = ("server", "byok", "both")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_MODELS = ("claude-opus-5-5",)  # Opus only; PROPWASH_MODELS can offer more

_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9.\-]{1,63}")  # fullmatch
# Browsers send header values as Latin-1 bytes and fetch() refuses anything outside it, so a
# password with accents or emoji could never arrive from the UI: printable ASCII only.
_PASSWORD_RE = re.compile(r"[ -~]+")  # fullmatch
# The per-address limit on wrong passwords doesn't stop someone with many addresses, and
# the cap on all of them together (web/app.py) still allows thousands of guesses a day, so
# a short password is refused rather than trusted with the key.
MIN_PASSWORD_CHARS = 8
_UNITS = {"s": 1, "sec": 1, "second": 1, "m": 60, "min": 60, "minute": 60,
          "h": 3600, "hr": 3600, "hour": 3600, "d": 86400, "day": 86400}
_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off", ""}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RateLimit:
    count: int
    window_s: float

    def __str__(self) -> str:
        for name, secs in (("day", 86400), ("hour", 3600), ("minute", 60)):
            if self.window_s == secs:
                return f"{self.count}/{name}"
        return f"{self.count}/{self.window_s:g}s"


@dataclass(frozen=True)
class Settings:
    api_key: str | None = field(default=None, repr=False)
    key_mode: KeyMode | None = None  # None resolves to "server" when the server can pay, else "byok"
    model: str = DEFAULT_MODEL
    models: tuple[str, ...] = DEFAULT_MODELS
    effort: str = "high"
    web_search: bool = True
    access_token: str | None = field(default=None, repr=False)
    # Unlocks the server's key for /api/chat in server and both modes (X-Propwash-Password).
    server_key_password: str | None = field(default=None, repr=False)
    rate_limit: RateLimit | None = RateLimit(20, 3600)
    # Uploads and analyses cost disk and CPU whoever pays for the model, so they are limited
    # per IP in every key mode, and the store as a whole is capped (oldest evicted first).
    upload_rate_limit: RateLimit | None = RateLimit(60, 3600)
    max_upload_mb: int = 64
    upload_quota_mb: int = 2048
    upload_ttl_hours: float = 24.0
    enable_transcripts: bool = False
    data: Path = paths.DATA
    trust_proxy: int = 0  # number of reverse-proxy hops whose X-Forwarded-For entries we believe
    fake_llm: bool = False  # PROPWASH_FAKE_LLM: scripted model (propwash.web.fake), no key needed

    def __post_init__(self) -> None:
        if self.key_mode is None:
            object.__setattr__(self, "key_mode", "server" if self.server_key else "byok")
        if self.key_mode not in KEY_MODES:
            raise ConfigError(f"PROPWASH_KEY_MODE must be one of {', '.join(KEY_MODES)}, got {self.key_mode!r}")
        if self.key_mode != "byok" and not self.server_key:
            raise ConfigError(f"PROPWASH_KEY_MODE={self.key_mode} needs ANTHROPIC_API_KEY "
                              "(or use PROPWASH_KEY_MODE=byok so each user brings a key)")
        if self.server_key_password_required:  # in byok it's ignored (with a warning), so not checked
            # never echo the value, or its length: these messages end up in deploy logs
            if not _PASSWORD_RE.fullmatch(self.server_key_password or ""):
                raise ConfigError("PROPWASH_SERVER_KEY_PASSWORD may only contain printable ASCII (letters, digits, "
                                  "spaces and symbols): browsers can't send other characters in a header")
            if len(self.server_key_password or "") < MIN_PASSWORD_CHARS:
                raise ConfigError(f"PROPWASH_SERVER_KEY_PASSWORD must be at least {MIN_PASSWORD_CHARS} characters: "
                                  "anyone who can reach the server can guess at it. A few unrelated words work.")
        if not self.models:
            raise ConfigError("PROPWASH_MODELS is empty")
        for m in (self.model, *self.models):
            if not _MODEL_RE.fullmatch(m):
                raise ConfigError(f"not a model id: {m!r}")
        if self.model not in self.models:
            raise ConfigError(f"PROPWASH_MODEL={self.model} is not in PROPWASH_MODELS ({','.join(self.models)})")
        if self.effort not in EFFORTS:
            raise ConfigError(f"PROPWASH_EFFORT must be one of {', '.join(EFFORTS)}, got {self.effort!r}")
        if not 1 <= self.max_upload_mb <= 10_240:
            raise ConfigError("PROPWASH_MAX_UPLOAD_MB must be between 1 and 10240")
        if self.upload_quota_mb < self.max_upload_mb:
            raise ConfigError(f"PROPWASH_UPLOAD_QUOTA_MB ({self.upload_quota_mb}) must be at least "
                              f"PROPWASH_MAX_UPLOAD_MB ({self.max_upload_mb})")
        if not self.upload_ttl_hours > 0:
            raise ConfigError("PROPWASH_UPLOAD_TTL_HOURS must be positive")
        if self.trust_proxy < 0:
            raise ConfigError("PROPWASH_TRUST_PROXY must be 0, 1 or a hop count")

    @property
    def server_key(self) -> bool:
        """Whether the server can pay for chat without a user key (the fake model counts)."""
        return bool(self.api_key) or self.fake_llm

    @property
    def server_key_password_required(self) -> bool:
        """Whether chat on the server's key needs the password. In byok mode there is no server
        key to unlock, so a password set there is ignored (the app logs that at startup)."""
        return bool(self.server_key_password) and self.key_mode != "byok"

    @property
    def uploads_dir(self) -> Path:
        return self.data / "uploads"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def upload_quota_bytes(self) -> int:
        return self.upload_quota_mb * 1024 * 1024

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        return cls(
            api_key=get("ANTHROPIC_API_KEY") or None,
            key_mode=get("PROPWASH_KEY_MODE").lower() or None,  # type: ignore[arg-type]  # checked in __post_init__
            model=get("PROPWASH_MODEL") or DEFAULT_MODEL,
            models=parse_list(get("PROPWASH_MODELS")) or DEFAULT_MODELS,
            effort=get("PROPWASH_EFFORT").lower() or "high",
            web_search=parse_bool("PROPWASH_WEB_SEARCH", get("PROPWASH_WEB_SEARCH") or "1"),
            access_token=get("PROPWASH_ACCESS_TOKEN") or None,
            server_key_password=get("PROPWASH_SERVER_KEY_PASSWORD") or None,
            rate_limit=parse_rate_limit(get("PROPWASH_RATE_LIMIT") or "20/hour"),  # empty = default; 'off' disables
            upload_rate_limit=parse_rate_limit(get("PROPWASH_UPLOAD_RATE_LIMIT") or "60/hour",
                                               "PROPWASH_UPLOAD_RATE_LIMIT"),
            max_upload_mb=parse_int("PROPWASH_MAX_UPLOAD_MB", get("PROPWASH_MAX_UPLOAD_MB") or "64"),
            upload_quota_mb=parse_int("PROPWASH_UPLOAD_QUOTA_MB", get("PROPWASH_UPLOAD_QUOTA_MB") or "2048"),
            upload_ttl_hours=parse_float("PROPWASH_UPLOAD_TTL_HOURS", get("PROPWASH_UPLOAD_TTL_HOURS") or "24"),
            # a typo stops the app like any other bad switch; on/off is decided by the check
            # the build and the MCP server share, so the three can't disagree
            enable_transcripts=parse_bool(TRANSCRIPTS_VAR, get(TRANSCRIPTS_VAR)) and transcripts_enabled(env),
            # the same normalization as propwash.paths (strip, ~, absolute), so uploads and the
            # index can't end up in two different directories
            data=paths.data_dir(get("PROPWASH_DATA")) if get("PROPWASH_DATA") else paths.DATA,
            trust_proxy=parse_hops(get("PROPWASH_TRUST_PROXY")),
            fake_llm=parse_bool("PROPWASH_FAKE_LLM", get("PROPWASH_FAKE_LLM")),
        )


def parse_bool(name: str, raw: str) -> bool:
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError(f"{name} must be 1/0 (or true/false), got {raw!r}")


def parse_int(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None


def parse_float(name: str, raw: str) -> float:
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None


def parse_list(raw: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x.strip() for x in raw.split(",") if x.strip()))


def parse_hops(raw: str) -> int:
    """'1'/'true' trusts one proxy (the usual single load balancer); 'N' trusts N hops."""
    v = raw.strip().lower()
    if v in _FALSE:
        return 0
    if v in _TRUE:
        return 1
    return parse_int("PROPWASH_TRUST_PROXY", v)


def parse_rate_limit(raw: str, name: str = "PROPWASH_RATE_LIMIT") -> RateLimit | None:
    """'20/hour', '100/day', '5/min', '30/2h'. Empty, '0' or 'off' disables the limit."""
    v = raw.strip().lower()
    if v in ("", "0", "off", "none", "unlimited"):
        return None
    m = re.fullmatch(r"(\d+)\s*/\s*(\d*)\s*([a-z]+)", v)
    unit = m and (m[3] if m[3] in _UNITS else m[3].removesuffix("s"))
    if not m or unit not in _UNITS or int(m[1]) < 1 or (m[2] and int(m[2]) < 1):
        raise ConfigError(f"{name} must look like '20/hour' (or 'off'), got {raw!r}")
    return RateLimit(int(m[1]), int(m[2] or 1) * _UNITS[unit])

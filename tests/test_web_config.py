"""Settings from the environment: defaults, key-mode resolution and validation."""

import re
from pathlib import Path

import pytest

from propwash import paths
from propwash.web.config import ConfigError, RateLimit, Settings, parse_rate_limit


def test_defaults_without_a_key_are_byok():
    s = Settings.from_env({})
    assert s.key_mode == "byok" and not s.server_key and s.api_key is None
    assert s.model == "claude-opus-5" and s.models == ("claude-opus-5", "claude-sonnet-5")
    assert s.effort == "high" and s.web_search and not s.enable_transcripts
    assert s.rate_limit == RateLimit(20, 3600)
    assert s.max_upload_mb == 64 and s.max_upload_bytes == 64 * 1024 * 1024 and s.upload_ttl_hours == 24
    assert s.access_token is None and s.trust_proxy == 0 and not s.fake_llm
    assert s.server_key_password is None and not s.server_key_password_required
    assert s.data == paths.DATA and s.uploads_dir == paths.DATA / "uploads"


def test_key_mode_resolution():
    assert Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-x"}).key_mode == "server"
    assert Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-x", "PROPWASH_KEY_MODE": "both"}).key_mode == "both"
    assert Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-x", "PROPWASH_KEY_MODE": "BYOK"}).key_mode == "byok"
    fake = Settings.from_env({"PROPWASH_FAKE_LLM": "1"})
    assert fake.key_mode == "server" and fake.server_key and fake.fake_llm
    with pytest.raises(ConfigError, match="needs ANTHROPIC_API_KEY"):
        Settings.from_env({"PROPWASH_KEY_MODE": "server"})
    with pytest.raises(ConfigError, match="needs ANTHROPIC_API_KEY"):
        Settings.from_env({"PROPWASH_KEY_MODE": "both"})
    with pytest.raises(ConfigError, match="PROPWASH_KEY_MODE must be one of"):
        Settings.from_env({"PROPWASH_KEY_MODE": "shared"})


def test_models_allowlist():
    s = Settings.from_env({"PROPWASH_MODELS": " claude-sonnet-5 , claude-opus-5,claude-sonnet-5",
                           "PROPWASH_MODEL": "claude-sonnet-5"})
    assert s.models == ("claude-sonnet-5", "claude-opus-5") and s.model == "claude-sonnet-5"
    with pytest.raises(ConfigError, match="not in PROPWASH_MODELS"):
        Settings.from_env({"PROPWASH_MODEL": "claude-opus-4-8"})
    with pytest.raises(ConfigError, match="not a model id"):
        Settings.from_env({"PROPWASH_MODELS": "claude-opus-5,Bad Model!"})


@pytest.mark.parametrize("raw,expected", [
    ("20/hour", RateLimit(20, 3600)), ("5/min", RateLimit(5, 60)), ("100/day", RateLimit(100, 86400)),
    ("30/2h", RateLimit(30, 7200)), ("3 / hours", RateLimit(3, 3600)), ("10/s", RateLimit(10, 1)),
    ("off", None), ("0", None), ("", None), ("none", None),
])
def test_rate_limit_parsing(raw, expected):
    assert parse_rate_limit(raw) == expected


@pytest.mark.parametrize("raw", ["20", "twenty/hour", "20/fortnight", "0/hour", "20/0h", "-1/hour"])
def test_rate_limit_rejects_garbage(raw):
    with pytest.raises(ConfigError, match="PROPWASH_RATE_LIMIT"):
        parse_rate_limit(raw)


def test_rate_limit_env_default_and_off():
    assert Settings.from_env({"PROPWASH_RATE_LIMIT": "off"}).rate_limit is None
    assert str(Settings.from_env({}).rate_limit) == "20/hour"
    assert str(Settings.from_env({"PROPWASH_RATE_LIMIT": ""}).rate_limit) == "20/hour"  # blank .env line


def test_direct_construction_resolves_key_mode():
    assert Settings().key_mode == "byok"
    assert Settings(fake_llm=True).key_mode == "server"
    assert Settings(api_key="sk-ant-x").key_mode == "server"


def test_scalar_validation():
    assert not Settings.from_env({"PROPWASH_WEB_SEARCH": "0"}).web_search
    assert Settings.from_env({"PROPWASH_ENABLE_TRANSCRIPTS": "true"}).enable_transcripts
    assert Settings.from_env({"PROPWASH_EFFORT": "Medium"}).effort == "medium"
    assert Settings.from_env({"PROPWASH_UPLOAD_TTL_HOURS": "0.5"}).upload_ttl_hours == 0.5
    for env, match in [({"PROPWASH_WEB_SEARCH": "maybe"}, "PROPWASH_WEB_SEARCH"),
                       ({"PROPWASH_EFFORT": "extreme"}, "PROPWASH_EFFORT"),
                       ({"PROPWASH_MAX_UPLOAD_MB": "lots"}, "PROPWASH_MAX_UPLOAD_MB"),
                       ({"PROPWASH_MAX_UPLOAD_MB": "0"}, "PROPWASH_MAX_UPLOAD_MB"),
                       ({"PROPWASH_UPLOAD_TTL_HOURS": "-1"}, "PROPWASH_UPLOAD_TTL_HOURS"),
                       ({"PROPWASH_UPLOAD_RATE_LIMIT": "lots"}, "PROPWASH_UPLOAD_RATE_LIMIT"),
                       ({"PROPWASH_UPLOAD_QUOTA_MB": "big"}, "PROPWASH_UPLOAD_QUOTA_MB"),
                       ({"PROPWASH_MAX_UPLOAD_MB": "512", "PROPWASH_UPLOAD_QUOTA_MB": "256"},
                        "PROPWASH_UPLOAD_QUOTA_MB .256. must be at least PROPWASH_MAX_UPLOAD_MB")]:
        with pytest.raises(ConfigError, match=match):
            Settings.from_env(env)


def test_transcripts_switch_is_the_shared_check_but_strict():
    """The web app, the build and the MCP server decide with one function
    (ingest.transcripts.transcripts_enabled); only the web app also refuses a typo."""
    from propwash.ingest.transcripts import transcripts_enabled

    for raw in ("", "0", "1", "true", "YES", " on ", "off", "no", "False"):
        env = {"PROPWASH_ENABLE_TRANSCRIPTS": raw}
        assert Settings.from_env(env).enable_transcripts == transcripts_enabled(env), raw
    assert transcripts_enabled({}) is False and transcripts_enabled({"PROPWASH_ENABLE_TRANSCRIPTS": "ture"}) is False
    with pytest.raises(ConfigError, match="PROPWASH_ENABLE_TRANSCRIPTS"):
        Settings.from_env({"PROPWASH_ENABLE_TRANSCRIPTS": "ture"})


def test_upload_limits():
    s = Settings.from_env({})
    assert s.upload_rate_limit == RateLimit(60, 3600) and s.upload_quota_mb == 2048
    assert s.upload_quota_bytes == 2048 * 1024 * 1024
    s = Settings.from_env({"PROPWASH_UPLOAD_RATE_LIMIT": "off", "PROPWASH_UPLOAD_QUOTA_MB": "10240",
                           "PROPWASH_MAX_UPLOAD_MB": "4096"})
    assert s.upload_rate_limit is None and s.upload_quota_mb == 10240


@pytest.mark.parametrize("raw", ["/tmp/pw-data", " /tmp/pw-data ", "~/pw-data", "rel-data", ""])
def test_data_dir_is_resolved_like_propwash_paths(raw):
    """One normalization for PROPWASH_DATA: `~` in an env file (no shell to expand it) or a
    relative path must not put the uploads somewhere other than the index."""
    s = Settings.from_env({"PROPWASH_DATA": raw})
    assert s.data.is_absolute()
    assert s.data == (Path(raw.strip()).expanduser().resolve() if raw.strip() else paths.DATA)
    if raw.strip():
        assert s.data == paths.data_dir(raw)


@pytest.mark.parametrize("raw,hops", [("", 0), ("0", 0), ("false", 0), ("1", 1), ("true", 1), ("2", 2)])
def test_trust_proxy_hops(raw, hops):
    assert Settings.from_env({"PROPWASH_TRUST_PROXY": raw}).trust_proxy == hops


def test_secrets_stay_out_of_repr():
    s = Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-secret-key", "PROPWASH_ACCESS_TOKEN": "tok-secret",
                           "PROPWASH_SERVER_KEY_PASSWORD": "pw-secret-value"})
    assert "sk-ant-secret-key" not in repr(s) and "tok-secret" not in repr(s) and "pw-secret" not in repr(s)


def test_server_key_password():
    key = {"ANTHROPIC_API_KEY": "sk-ant-x"}
    s = Settings.from_env({**key, "PROPWASH_KEY_MODE": "both", "PROPWASH_SERVER_KEY_PASSWORD": "  open sesame 42  "})
    assert s.server_key_password == "open sesame 42" and s.server_key_password_required
    assert Settings.from_env({**key, "PROPWASH_SERVER_KEY_PASSWORD": "twelve chars"}).server_key_password_required
    assert Settings.from_env({**key, "PROPWASH_SERVER_KEY_PASSWORD": " "}).server_key_password is None  # blank line
    byok = Settings.from_env({"PROPWASH_SERVER_KEY_PASSWORD": "open sesame 42"})
    assert byok.key_mode == "byok" and not byok.server_key_password_required  # nothing to unlock; warned at startup
    assert Settings(fake_llm=True, key_mode="both", server_key_password="twelve chars").server_key_password_required


@pytest.mark.parametrize("mode", ["server", "both"])
@pytest.mark.parametrize("bad", ["pässwörd and more", "tab\there and more", "key 🔑 and more", "line\nbreak more"])
def test_server_key_password_must_be_sendable_and_is_not_echoed(bad, mode):
    with pytest.raises(ConfigError, match="PROPWASH_SERVER_KEY_PASSWORD may only contain printable ASCII") as e:
        Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-x", "PROPWASH_KEY_MODE": mode,
                           "PROPWASH_SERVER_KEY_PASSWORD": bad})
    assert bad not in str(e.value)


@pytest.mark.parametrize("mode", ["server", "both"])
def test_server_key_password_needs_twelve_characters(mode):
    key = {"ANTHROPIC_API_KEY": "sk-ant-x", "PROPWASH_KEY_MODE": mode}
    for short in ("Zq9", "hunter2", "  elevenchars  "):  # counted after trimming: 11
        with pytest.raises(ConfigError, match="PROPWASH_SERVER_KEY_PASSWORD must be at least 12 characters") as e:
            Settings.from_env({**key, "PROPWASH_SERVER_KEY_PASSWORD": short})
        assert short.strip() not in str(e.value) and re.findall(r"\d+", str(e.value)) == ["12"]  # not even its length
    assert Settings.from_env({**key, "PROPWASH_SERVER_KEY_PASSWORD": "twelve chars"}).server_key_password_required


@pytest.mark.parametrize("ignored", ["pässwort", "short", "key 🔑", "tab\there"])
def test_byok_ignores_the_password_so_does_not_check_it(ignored):
    """byok is unchanged by a password, which it ignores (with a startup warning): a value a
    shared .env meant for another deployment must not stop it from starting."""
    s = Settings.from_env({"PROPWASH_KEY_MODE": "byok", "PROPWASH_SERVER_KEY_PASSWORD": ignored})
    assert s.key_mode == "byok" and not s.server_key_password_required

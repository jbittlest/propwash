"""One chat turn: stream Claude, run tools, and yield the UI events of docs/web-design.md.

A manual loop rather than the SDK tool runner: we forward per-token text, thinking summaries
and tool activity as they happen, the server tools (web search/fetch) can end a response with
pause_turn, which the Python runner doesn't resume, and the client (whose key pays) changes
per request.

The browser owns the conversation. It sends its stored history back verbatim and appends
whatever the `history` event carries, so that event must hold the blocks exactly as the API
returned them. SDK blocks are dumped the way the SDK itself echoes a response's content into
the next request: by_alias (the fallback block's `from` field is `from_` in Python) and
exclude_unset, which keeps the fields the API sent, including explicit nulls such as a web
search citation's `title: null` that the request schema requires, and drops the ones it
didn't. Earlier turns are never edited; thinking blocks go back as-is. A turn that fails or
is refused emits no `history`, so a retry resends the same message against the same history
instead of stacking a half-finished turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable, Collection
from dataclasses import dataclass, field
from typing import Any

import anthropic
import httpx2

from .config import Settings
from .prompt import system_prompt
from .tools import FIRMWARES, VERSION_PATTERN, ToolRegistry, ToolResult

log = logging.getLogger("propwash.web")

MAX_TOKENS = 64_000
MAX_MODEL_CALLS = 16
MAX_CONTINUATIONS = 5
MAX_INLINE_TEXT_BYTES = 200 * 1024  # "200 KB" as the UI counts it; longer CLI text is read by file_id
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models documented to accept fallbacks="default" with FALLBACK_BETA. Others get neither the
# header nor the parameter: Fable 5.1, say, takes only the array form under another header,
# and pairing a header with the wrong form is a 400.
FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-opus-5"})

Event = dict[str, Any]
ClientFactory = Callable[[str | None], Any]


def event(event_type: str, /, **data: Any) -> Event:
    return {"event": event_type, "data": data}


def request_params(settings: Settings, registry: ToolRegistry, model: str,
                   messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Everything before `messages` is identical on every request (cache prefix)."""
    params: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": settings.effort},
        "system": [{"type": "text", "text": system_prompt(settings.web_search, registry.transcripts),
                    "cache_control": {"type": "ephemeral"}}],
        "tools": registry.definitions(),
        "messages": messages,
        "cache_control": {"type": "ephemeral"},
    }
    if model in FALLBACK_MODELS:
        params["betas"] = [FALLBACK_BETA]
        params["fallbacks"] = "default"
    return params


def dump_block(block: Any) -> dict[str, Any]:
    """An SDK content block as the API sent it (the SDK's own request serialization)."""
    if isinstance(block, dict):
        return dict(block)
    return block.model_dump(mode="json", by_alias=True, exclude_unset=True,
                            exclude=getattr(block, "__api_exclude__", None), warnings=False)


def echo_content(blocks: list[Any]) -> list[dict[str, Any]]:
    """The assistant content to keep in history. After a mid-output fallback, the declined
    model's thinking, tool_use and unpaired server_tool_use blocks before the last `fallback`
    block must not be sent back (API rule for echoing fallback turns); the rest is unchanged."""
    out = [dump_block(b) for b in blocks]
    last = max((i for i, b in enumerate(out) if b.get("type") == "fallback"), default=-1)
    if last <= 0:
        return out
    results = {b.get("tool_use_id") for b in out if str(b.get("type", "")).endswith("_tool_result")}

    def keep(b: dict[str, Any]) -> bool:
        t = str(b.get("type", ""))
        return t in ("text", "fallback") or t.endswith("_tool_result") or (
            t == "server_tool_use" and b.get("id") in results)

    return [b for b in out[:last] if keep(b)] + out[last:]


def build_user_message(text: str, attachments: list[dict[str, Any]], context: dict[str, Any] | None,
                       inline: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The new user turn: the pilot's text, inline CLI text, then a context block with the
    selected firmware/version and the attachments. Per-request context lives here, never in the
    system prompt, so the cached prefix stays byte-identical.

    attachments: [{"file_id", "name", "kind", "log_count"?, "log_index"?}] already resolved
    against the upload store; log_count/log_index describe a multi-log blackbox file and the
    log the pilot picked in it.
    inline: [{"name", "text", "file_id"?}] CLI text read over Web Serial or pasted; the text is
    capped here (MAX_INLINE_TEXT_BYTES), the stored file behind file_id is not."""
    blocks: list[dict[str, Any]] = []
    if text.strip():
        blocks.append({"type": "text", "text": text})
    for att in inline or []:
        body = _cap_bytes(att["text"], MAX_INLINE_TEXT_BYTES, bool(att.get("file_id")))
        fid = f' file_id="{att["file_id"]}"' if att.get("file_id") else ""
        blocks.append({"type": "text", "text": f'<attachment kind="cli_text" name="{_label(att["name"])}"{fid}>\n'
                                               f"{body}\n</attachment>"})
    lines: list[str] = []
    fw = (context or {}).get("firmware")
    version = (context or {}).get("version")
    if fw in FIRMWARES:
        ok_version = isinstance(version, str) and re.fullmatch(VERSION_PATTERN, version) and ".." not in version
        lines.append(f"Selected firmware: {fw}" + (f" {version}" if ok_version else ""))
    if attachments:
        lines.append("Attachments:")
        lines += [_attachment_line(a) for a in attachments]
    if lines:
        blocks.append({"type": "text", "text": "<context>\n" + "\n".join(lines) + "\n</context>"})
    return {"role": "user", "content": blocks}


def _attachment_line(a: dict[str, Any]) -> str:
    extra = f", logs: {a['log_count']}" if (a.get("log_count") or 0) > 1 else ""
    if a.get("log_index"):
        extra += f", selected log_index: {a['log_index']}"
    return f"- {_label(a['name'])} (kind: {a['kind']}, file_id: {a['file_id']}{extra})"


def _label(name: str) -> str:
    return re.sub(r"[\x00-\x1f\"<>]+", " ", name).strip()[:120] or "attachment"


def _cap_bytes(text: str, limit: int, stored: bool = False) -> str:
    raw = text.encode()
    if len(raw) <= limit:
        return text
    rest = "; analyze_cli_dump with the file_id reads all of it" if stored else ""
    return raw[:limit].decode(errors="ignore") + f"\n[truncated at {limit // 1024} KB of {len(raw) // 1024} KB{rest}]"


# ------------------------------------------------------------------ the loop

async def run_turn(client: Any, *, settings: Settings, registry: ToolRegistry, model: str,
                   history: list[dict[str, Any]], user_message: dict[str, Any], byok: bool = False,
                   max_model_calls: int = MAX_MODEL_CALLS) -> AsyncIterator[Event]:
    """Yield SSE events for one user turn. Never raises for API or tool failures (they become
    `error` events); cancellation (the browser went away) propagates and stops the stream."""
    messages = [*history, user_message]
    new_messages = [user_message]
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    seen_sources: set[str] = set()
    calls = _Calls()
    fallback_noted = False
    n_calls = continuations = 0
    last_stop = None
    failure: dict[str, Any] | None = None  # set when the turn ends in an `error` (no history)
    unfinished = "not run"  # tool_end summary for calls still open when the turn ends

    yield event("start", model=model)
    while True:
        if n_calls >= max_model_calls or continuations > MAX_CONTINUATIONS:
            if last_stop == "pause_turn":
                # A paused response ends in a server_tool_use awaiting its result; stored history
                # ending there could make every later request fail, so this turn is dropped.
                failure = {"code": "incomplete", "message": "Web search was still running when the turn hit its "
                                                            "step limit. Ask again, perhaps more narrowly."}
                unfinished = "stopped at the step limit"
                break
            yield event("notice", message=f"Stopped after {max_model_calls} model calls in one turn. "
                                          "Send a follow-up to let it continue.")
            break
        n_calls += 1
        announced_before = set(calls.names)
        try:
            async with client.beta.messages.stream(**request_params(settings, registry, model, messages)) as stream:
                async for ev in stream:
                    for out in _forward(ev, calls, seen_sources):
                        if out["event"] == "notice":
                            fallback_noted = True
                        yield out
                final = await stream.get_final_message()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - every failure ends the turn with an error event
            failure, unfinished = api_error(e, model, byok), "not run: the turn failed"
            break

        last_stop = final.stop_reason
        _add_usage(usage, final.usage)
        yield event("usage", **usage)
        if not fallback_noted and (served_by := _fallback_model(final)):
            fallback_noted = True
            yield event("notice", message=f"{model} declined this request, so {served_by} answered it.")

        if final.stop_reason == "refusal":
            failure, unfinished = _refusal(final), "not run: the request was declined"
            break

        content = echo_content(final.content)
        for b in content:  # tool calls whose stop event carried no block (raw event streams)
            if b.get("type") in ("tool_use", "server_tool_use"):
                for out in calls.start(b):
                    yield out
        # calls streamed before a fallback boundary that echo_content dropped: they never run
        dropped = set(calls.names) - announced_before - {b.get("id") for b in content}
        for out in calls.close("not run: another model took over this answer", dropped):
            yield out
        assistant = {"role": "assistant", "content": content}
        messages.append(assistant)
        new_messages.append(assistant)
        uses = [b for b in content if b.get("type") == "tool_use"]

        if final.stop_reason == "tool_use" and uses:
            results: dict[str, ToolResult] = {}
            async for out in _execute(uses, registry, results, calls, seen_sources):
                yield out
            tool_results = {"role": "user", "content": [_tool_result(u["id"], results[u["id"]]) for u in uses]}
            messages.append(tool_results)
            new_messages.append(tool_results)
            continue
        if final.stop_reason == "pause_turn":  # resume: same messages, no extra user text
            continuations += 1
            continue
        if final.stop_reason == "max_tokens":
            yield event("notice", message="The answer was cut off at the length limit. Ask it to continue.")
        elif final.stop_reason == "model_context_window_exceeded":
            yield event("notice", message="This conversation is too long for the model. Start a new chat.")
        if uses:  # cut off mid tool call: close the calls so the history stays valid to resend
            skipped = {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                 "content": "Not run: the response ended before the tool call completed."} for u in uses]}
            messages.append(skipped)
            new_messages.append(skipped)
            for out in calls.close("not run: the answer was cut off", {u["id"] for u in uses}):
                yield out
        break

    for out in calls.close(unfinished):
        yield out
    if failure:
        yield event("error", **failure)
    else:
        yield event("history", messages=new_messages)
    yield event("done")


@dataclass
class _Calls:
    """Tool calls shown to the browser. Each tool_start gets exactly one tool_end, also for a
    call that never ran (cut off, dropped at a fallback boundary, or in a turn that failed),
    so no chip is left spinning."""
    names: dict[str, str] = field(default_factory=dict)  # every announced id -> tool name
    open: dict[str, None] = field(default_factory=dict)  # announced, no tool_end yet (ordered)
    server: set[str] = field(default_factory=set)  # server_tool_use ids, whose result is a block

    def start(self, b: dict[str, Any]) -> list[Event]:
        if b["id"] in self.names:
            return []
        self.names[b["id"]], self.open[b["id"]] = b["name"], None
        if b["type"] == "server_tool_use":
            self.server.add(b["id"])
        return [event("tool_start", id=b["id"], name=b["name"], input=b.get("input") or {},
                      server=b["type"] == "server_tool_use")]

    def end(self, call_id: str, ok: bool, summary: str, plots: list[str] | None = None) -> list[Event]:
        if call_id not in self.open:
            return []
        del self.open[call_id]
        return [event("tool_end", id=call_id, name=self.names[call_id], ok=ok, summary=summary, plots=plots or [])]

    def close(self, summary: str, ids: Collection[str] | None = None) -> list[Event]:
        """tool_end (failed, with `summary`) for the open calls among ids (default: all)."""
        return [e for i in list(self.open) if ids is None or i in ids for e in self.end(i, False, summary)]


def _forward(ev: Any, calls: _Calls, seen: set[str]) -> list[Event]:
    t = getattr(ev, "type", None)
    if t == "content_block_delta":
        d = ev.delta
        if d.type == "text_delta" and d.text:
            return [event("text", text=d.text)]
        if d.type == "thinking_delta" and d.thinking:
            return [event("thinking", text=d.thinking)]
        return []
    if t != "content_block_stop" or getattr(ev, "content_block", None) is None:
        return []
    b = dump_block(ev.content_block)
    bt = str(b.get("type", ""))
    if bt in ("tool_use", "server_tool_use"):
        return calls.start(b)
    if bt.endswith("_tool_result") and b.get("tool_use_id") in calls.server:
        name = calls.names[b["tool_use_id"]]
        ok, summary, sources = _server_result(bt, name, b.get("content"))
        return calls.end(b["tool_use_id"], ok, summary) + _new_sources(sources, seen)
    if bt == "fallback":
        src = (b.get("from") or {}).get("model", "the model")
        dst = (b.get("to") or {}).get("model", "a fallback model")
        return [event("notice", message=f"{src} declined part of this request; {dst} answered the rest.")]
    return []


def _server_result(block_type: str, name: str, content: Any) -> tuple[bool, str, list[dict[str, str]]]:
    if isinstance(content, dict) and "error_code" in content:
        return False, f"{name} failed: {content['error_code']}", []
    if block_type == "web_search_tool_result" and isinstance(content, list):
        hits = [c for c in content if isinstance(c, dict) and c.get("url")]
        n = len(hits)
        return True, f"{n} web result{'' if n == 1 else 's'}", [
            {"title": c.get("title") or c["url"], "url": c["url"], "kind": "web"} for c in hits]
    if block_type == "web_fetch_tool_result" and isinstance(content, dict) and content.get("url"):
        url = content["url"]
        title = ((content.get("content") or {}).get("title")) or url
        return True, f"fetched {re.sub(r'^https?://', '', url)[:80]}", [{"title": title, "url": url, "kind": "web"}]
    return True, "done", []


def _new_sources(sources: list[dict[str, str]], seen: set[str]) -> list[Event]:
    out = []
    for s in sources:
        if s["url"] not in seen:
            seen.add(s["url"])
            out.append(event("source", title=s["title"], url=s["url"], kind=s["kind"]))
    return out


async def _execute(uses: list[dict[str, Any]], registry: ToolRegistry, results: dict[str, ToolResult],
                   calls: _Calls, seen: set[str]) -> AsyncIterator[Event]:
    """Run every client tool call of one response concurrently; report each as it finishes."""
    tasks = {asyncio.create_task(registry.execute(u["name"], u.get("input"))): u for u in uses}
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                u = tasks[task]
                r = results[u["id"]] = task.result()
                for out in calls.end(u["id"], not r.is_error, r.summary, r.plots) + _new_sources(r.sources, seen):
                    yield out
    finally:
        for task in pending:
            task.cancel()


def _tool_result(tool_use_id: str, r: ToolResult) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": r.content}
    if r.is_error:
        block["is_error"] = True
    return block


def _add_usage(total: dict[str, int], u: Any) -> None:
    for k in total:
        total[k] += getattr(u, k, None) or 0


def _fallback_model(final: Any) -> str | None:
    """The model that answered in place of the requested one, or None. The documented signal
    is a `fallback_message` entry in usage.iterations (sticky-routed turns carry no fallback
    block, and a model id can be spelled differently from the one requested)."""
    for it in getattr(getattr(final, "usage", None), "iterations", None) or []:
        if getattr(it, "type", None) == "fallback_message":
            return getattr(it, "model", None) or getattr(final, "model", None) or "a fallback model"
    return None


def _refusal(final: Any) -> dict[str, str]:
    category = getattr(getattr(final, "stop_details", None), "category", None)
    why = f" (policy category: {category.replace('_', ' ')})" if category else ""
    return {"code": "refusal", "message": f"Claude declined to answer this{why}. Rephrase the question, "
                                          "or start a new chat if it keeps happening."}


# HTTP errors are told apart by class, most specific first. An `error` event inside the stream
# arrives on a 200 response, so the SDK raises the base APIStatusError and only the error
# type in its body says what happened.
_ERROR_TYPES = ((anthropic.AuthenticationError, "authentication_error"),
                (anthropic.PermissionDeniedError, "permission_error"), (anthropic.NotFoundError, "not_found_error"),
                (anthropic.RateLimitError, "rate_limit_error"), (anthropic.BadRequestError, "invalid_request_error"),
                (anthropic.OverloadedError, "overloaded_error"))


def api_error(e: BaseException, model: str, byok: bool) -> dict[str, Any]:
    """Map an SDK error to a message for the browser. Never echoes the key."""
    if isinstance(e, anthropic.APIStatusError):
        kind = next((t for cls, t in _ERROR_TYPES if isinstance(e, cls)), None) or e.type
        if kind == "authentication_error":
            return {"code": "auth_failed", "message": "Anthropic rejected your API key. Check it in Settings."
                    if byok else "Anthropic rejected this server's API key. Tell the operator."}
        if kind == "permission_error":
            return {"code": "permission_denied", "message": f"This API key isn't allowed to use {model} "
                                                            "(or a feature the request needs)."}
        if kind == "not_found_error":
            return {"code": "model_not_found", "message": f"The model {model} isn't available to this API key."}
        if kind == "rate_limit_error":
            retry = _retry_after(e)
            msg = "Anthropic's rate limit was reached" + (f"; retry in {retry} s." if retry else "; try again shortly.")
            return {"code": "rate_limited", "message": msg, **({"retry_after": retry} if retry else {})}
        if kind == "invalid_request_error":
            return {"code": "bad_request", "message": f"Anthropic rejected the request: {_api_message(e)}"}
        if kind == "overloaded_error" or e.status_code == 529:
            return {"code": "overloaded", "message": "Anthropic's API is overloaded right now. Try again in a minute."}
        where = f" ({e.status_code})" if e.status_code >= 400 else " partway through the answer"
        return {"code": "api_error", "message": f"Anthropic API error{where}. Try again."}
    if isinstance(e, anthropic.APIConnectionError):
        return {"code": "connection_error", "message": "Couldn't reach the Anthropic API. Try again."}
    if isinstance(e, httpx2.RequestError):  # a connection dropped mid-stream: the SDK doesn't wrap it
        return {"code": "connection_error", "message": "Lost the connection to the Anthropic API partway through "
                                                       "the answer. Try again."}
    log.exception("chat turn failed", exc_info=e)
    return {"code": "internal", "message": "Something went wrong on the server."}


def _retry_after(e: anthropic.APIStatusError) -> int | None:
    try:
        return max(1, round(float(e.response.headers.get("retry-after", ""))))
    except (TypeError, ValueError, AttributeError):
        return None


def _api_message(e: anthropic.APIStatusError) -> str:
    body = e.body if isinstance(e.body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    msg = err.get("message") if isinstance(err, dict) else None
    return str(msg or e.message)[:500]

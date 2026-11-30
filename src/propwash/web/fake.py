"""A scripted stand-in for AsyncAnthropic: PROPWASH_FAKE_LLM=1, UI development, tests, demos.

It implements only what the agent uses: `client.beta.messages.stream(**params)` as an async
context manager whose stream yields events and returns `get_final_message()`. Replies are
written as API-shaped content blocks, expanded into the raw SSE events the API would send
(text and thinking in small deltas, tool input as partial JSON), and fed through the SDK's
own accumulator. So the agent sees exactly the event and message types of a real stream, and
history round-trips the same way.

The default responder is the demo script: first it plans (a thinking summary, a sentence, and
tool calls to the real propwash tools: `setting` dyn_notch_count, `search_docs` "rpm filter",
plus the matching analyzer for an attached file), then it answers in markdown from the actual
tool results, labelled "(demo mode: scripted response)". Tests pass their own replies instead.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx2
from anthropic._models import construct_type
from anthropic.lib.streaming._beta_messages import accumulate_event, build_events
from anthropic.types.beta import BetaRawMessageStreamEvent

DEMO_LABEL = "(demo mode: scripted response)"


@dataclass
class Reply:
    """One scripted model response. `error` raises when the request is made; `error_mid_stream`
    raises after the first content block, as an API `error` event would."""
    blocks: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = "end_turn"
    stop_details: dict[str, Any] | None = None
    model: str | None = None
    usage: dict[str, int] | None = None
    error: BaseException | None = None
    error_mid_stream: BaseException | None = None


Responder = Callable[[dict[str, Any]], Reply]
_ids = itertools.count(1)


def text(s: str) -> dict[str, Any]:
    return {"type": "text", "text": s}


def thinking(s: str) -> dict[str, Any]:
    return {"type": "thinking", "thinking": s, "signature": "fake-signature"}


def tool_use(name: str, input: dict[str, Any], id: str | None = None) -> dict[str, Any]:
    return {"type": "tool_use", "id": id or f"toolu_fake_{next(_ids):04d}", "name": name, "input": input}


def fallback_usage(served_by: str, declined: str = "claude-opus-5") -> dict[str, Any]:
    """Reply.usage for a response a fallback model served: usage.iterations names the declined
    hop and the serving one, which is how the API reports it (with or without a fallback block)."""
    hop = {"input_tokens": 100, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    return {"iterations": [{"type": "message", "model": declined, **hop},
                           {"type": "fallback_message", "model": served_by, **hop}]}


class FakeAnthropic:
    def __init__(self, replies: Responder | Iterable[Reply] | None = None, *, delay: float = 0.0):
        if replies is None:
            self._respond: Responder = demo_reply
        elif callable(replies):
            self._respond = replies
        else:
            queue = iter(list(replies))
            self._respond = lambda params: next(queue)
        self.delay = delay
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **params: Any) -> _StreamManager:
        self.requests.append(copy.deepcopy(params))
        return _StreamManager(self._respond, params, self.delay)


class _StreamManager:
    def __init__(self, respond: Responder, params: dict[str, Any], delay: float):
        self._respond, self._params, self._delay = respond, params, delay

    async def __aenter__(self) -> _FakeStream:
        reply = self._respond(self._params)
        if reply.error is not None:
            raise reply.error
        return _FakeStream(reply, self._params, self._delay)

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeStream:
    def __init__(self, reply: Reply, params: dict[str, Any], delay: float):
        self._reply, self._delay = reply, delay
        self._raw = raw_events(reply, reply.model or params["model"], len(params["messages"]))
        self._final: Any = None
        self._consumed = False

    async def __aiter__(self) -> AsyncIterator[Any]:
        snapshot: Any = None
        bufs: dict[int, bytes] = {}
        headers = httpx2.Headers()
        self._consumed = True
        for raw in self._raw:
            if self._delay:
                await asyncio.sleep(self._delay)
            ev = construct_type(type_=BetaRawMessageStreamEvent, value=raw)
            snapshot = accumulate_event(event=ev, current_snapshot=snapshot, json_bufs=bufs, request_headers=headers)
            for out in build_events(event=ev, message_snapshot=snapshot):
                yield out
            if self._reply.error_mid_stream is not None and raw["type"] == "content_block_stop":
                raise self._reply.error_mid_stream
        self._final = snapshot

    async def get_final_message(self) -> Any:
        if not self._consumed:
            async for _ in self:
                pass
        return self._final


def raw_events(reply: Reply, model: str, n_messages: int) -> list[dict[str, Any]]:
    """The API's streaming events for a reply, with usage that looks like a cached conversation."""
    u = {"input_tokens": 60 + 40 * n_messages, "cache_read_input_tokens": 3500 if n_messages > 1 else 0,
         "cache_creation_input_tokens": 300 if n_messages > 1 else 3500, **(reply.usage or {})}
    out_tokens = u.pop("output_tokens", None) or max(1, sum(len(json.dumps(b)) for b in reply.blocks) // 4)
    evs: list[dict[str, Any]] = [{"type": "message_start", "message": {
        "id": f"msg_fake_{next(_ids):04d}", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {**u, "output_tokens": 1}}}]
    for i, b in enumerate(reply.blocks):
        t = b["type"]
        if t == "text":
            evs.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
            evs += [{"type": "content_block_delta", "index": i, "delta": {"type": "citations_delta", "citation": c}}
                    for c in b.get("citations") or []]
            evs += [{"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": c}}
                    for c in _chunks(b["text"])]
        elif t == "thinking":
            evs.append({"type": "content_block_start", "index": i,
                        "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            evs += [{"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": c}}
                    for c in _chunks(b["thinking"])]
            evs.append({"type": "content_block_delta", "index": i,
                        "delta": {"type": "signature_delta", "signature": b["signature"]}})
        elif t in ("tool_use", "server_tool_use"):
            evs.append({"type": "content_block_start", "index": i, "content_block": {**b, "input": {}}})
            js = json.dumps(b["input"])
            evs += [{"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta",
                                                                          "partial_json": js[k:k + 24]}}
                    for k in range(0, len(js), 24)]
        else:  # server tool results and fallback markers arrive whole
            evs.append({"type": "content_block_start", "index": i, "content_block": b})
        evs.append({"type": "content_block_stop", "index": i})
    evs.append({"type": "message_delta", "delta": {"stop_reason": reply.stop_reason, "stop_sequence": None,
                                                   "stop_details": reply.stop_details},
                "usage": {**u, "output_tokens": out_tokens}})
    evs.append({"type": "message_stop"})
    return evs


def _chunks(s: str, words: int = 3) -> list[str]:
    parts = re.findall(r"\S+\s*|\s+", s)
    return ["".join(parts[i:i + words]) for i in range(0, len(parts), words)] or [s]


# ------------------------------------------------------------------ the demo script

def demo_reply(params: dict[str, Any]) -> Reply:
    messages = params["messages"]
    last = messages[-1]
    if last["role"] == "user" and _tool_results(last):
        return _answer(messages)
    return _plan(last)


def _texts(msg: dict[str, Any]) -> str:
    c = msg["content"]
    return c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c if b.get("type") == "text")


def _tool_results(msg: dict[str, Any]) -> list[dict[str, Any]]:
    c = msg["content"]
    return [] if isinstance(c, str) else [b for b in c if b.get("type") == "tool_result"]


def _plan(user: dict[str, Any]) -> Reply:
    body = _texts(user)
    ctx = re.search(r"^Selected firmware: (betaflight|inav|ardupilot)(?: (\S+))?$", body, re.MULTILINE)
    version = (ctx[2] if ctx and ctx[1] == "betaflight" and ctx[2] else None) or "4.5"
    calls = [tool_use("setting", {"name": "dyn_notch_count", "firmware": "betaflight", "version": version}),
             tool_use("search_docs", {"query": "rpm filter", "firmware": "betaflight", "limit": 3})]
    analyzers = {"blackbox": "analyze_blackbox", "ardupilot": "analyze_ardupilot_log", "cli": "analyze_cli_dump"}
    for kind, file_id, log_index in re.findall(
            r"\(kind: (\w+), file_id: ([0-9a-f]{32})(?:, logs: \d+)?(?:, selected log_index: (\d+))?\)", body):
        if kind in analyzers:
            args: dict[str, Any] = {"file_id": file_id}
            if kind == "blackbox" and log_index:
                args["log_index"] = int(log_index)
            calls.append(tool_use(analyzers[kind], args))
    plan = (f"Scripted plan: look up the Betaflight {version} default for dyn_notch_count, search the docs "
            "for the RPM filter" + (", and run the analyzer on the attachment" if len(calls) > 2 else "") + ".")
    return Reply([thinking(plan), text(f"{DEMO_LABEL} Checking the firmware data first.\n\n"), *calls],
                 stop_reason="tool_use")


def _answer(messages: list[dict[str, Any]]) -> Reply:
    calls = {b["id"]: b for b in messages[-2]["content"] if b.get("type") == "tool_use"}
    data, judgment = [], []
    for r in _tool_results(messages[-1]):
        call = calls.get(r["tool_use_id"], {})
        try:
            result = json.loads(r["content"]) if isinstance(r["content"], str) else {}
        except ValueError:
            result = {}
        name = call.get("name")
        if r.get("is_error") or not isinstance(result, (dict, list)) or (isinstance(result, dict) and "error" in result):
            err = result.get("error") if isinstance(result, dict) else None
            data.append(f"- `{name}` failed: {err or 'no result'}")
        elif name == "setting":
            data.append(_setting_line(result))
            desc = _first_detail(result).get("description", "")
            if m := re.search(r"With RPM filtering[^.]*\.", desc):
                judgment.append(f"The firmware's own description says: \"{m[0]}\"")
        elif name == "search_docs":
            seen: dict[str, str] = {}
            for row in result:
                seen.setdefault(row.get("url", ""), row.get("title", "doc"))
            links = ", ".join(f"[{t}]({u})" for u, t in seen.items() if u)
            data.append(f"- RPM filter documentation: {links or 'no matches'}")
        else:
            findings = result.get("findings", []) if isinstance(result, dict) else []
            top = "; ".join(f["message"] for f in findings[:3])
            data.append(f"- `{name}` on {result.get('file', 'the attachment')}: {len(findings)} findings"
                        + (f". Top: {top}" if top else ""))
    body = (f"{DEMO_LABEL}\n\n**What the data shows**\n\n" + "\n".join(data) + "\n\n**Judgment**\n\n"
            + (" ".join(judgment) + " " if judgment else "")
            + "Start from the analyzer findings and the defaults above, and change one thing at a time.\n\n"
            "_This answer is scripted: the tool results are real, the wording isn't. Configure an "
            "Anthropic API key for real answers._")
    return Reply([text(body)], stop_reason="end_turn")


def _first_detail(result: dict[str, Any]) -> dict[str, Any]:
    res = result.get("results") or [{}]
    return (res[0].get("details") or [{}])[0]


def _setting_line(result: dict[str, Any]) -> str:
    if result.get("not_found"):
        return f"- `{result.get('query')}` isn't a setting here (did you mean {', '.join(result.get('did_you_mean', [])[:3])}?)"
    d = _first_detail(result)
    rng = f" (range {d['min']} to {d['max']})" if "min" in d and "max" in d else ""
    cite = f" ([{d['source'].split('/', 1)[-1]}]({d['source_url']}))" if d.get("source_url") else ""
    return f"- Betaflight {d.get('version')}: `{d.get('name')}` defaults to **{d.get('default_value')}**{rng}{cite}."

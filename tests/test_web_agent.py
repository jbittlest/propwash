"""The agent loop against scripted model replies (propwash.web.fake): tool round trips,
parallel tools, pause_turn, refusal, max_tokens, API errors, fallbacks, and the shape of the
history the browser stores and sends back."""

import asyncio
import json
import time
from pathlib import Path

import anthropic
import httpx2
import pytest

from propwash.web.agent import (
    FALLBACK_BETA,
    MAX_CONTINUATIONS,
    build_user_message,
    echo_content,
    request_params,
    run_turn,
)
from propwash.web.config import Settings
from propwash.web.fake import (
    FakeAnthropic,
    Reply,
    demo_reply,
    fallback_usage,
    raw_events,
    text,
    thinking,
    tool_use,
)
from propwash.web.prompt import system_prompt
from propwash.web.tools import ToolResult

KEY = "sk-ant-api03-" + "k" * 40


class StubRegistry:
    """Deterministic tools: `echo` returns its input, `slow` sleeps, `boom` fails."""
    transcripts = False

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def definitions(self):
        return [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
                for n in ("boom", "echo", "slow")] + [{"type": "web_search_20260209", "name": "web_search",
                                                      "max_uses": 5}]

    async def execute(self, name, args):
        self.calls.append((name, args))
        if name == "slow":
            await asyncio.sleep(0.3)
        if name == "boom":
            return ToolResult(content='{"error":"broken"}', summary="boom: failed", is_error=True)
        return ToolResult(content=json.dumps({"echo": args}), summary=f"{name} ok",
                          sources=[{"title": "Doc", "url": "https://example.com/doc", "kind": "doc"}])


def turn(replies, *, model="claude-opus-5", history=None, message="hello", byok=False, **kw):
    client = FakeAnthropic(replies)
    reg = StubRegistry()
    user = build_user_message(message, [], None)

    async def collect():
        return [e async for e in run_turn(client, settings=Settings(data=Path("/tmp")), registry=reg, model=model,
                                          history=history or [], user_message=user, byok=byok, **kw)]

    events = asyncio.run(collect())
    return events, client, reg, user


def of(events, kind):
    return [e["data"] for e in events if e["event"] == kind]


def history(events):
    h = of(events, "history")
    return h[0]["messages"] if h else None


def api_error(cls, status, body=None, headers=None):
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx2.Response(status, request=req, headers=headers or {}, json=body or {})
    return cls(f"Error code: {status}", response=resp, body=body)


def no_nones(obj):
    if isinstance(obj, dict):
        return all(v is not None and no_nones(v) for v in obj.values())
    if isinstance(obj, list):
        return all(no_nones(v) for v in obj)
    return True


def assert_chips_settle(events):
    """Every tool_start has exactly one tool_end, after it: no chip is left spinning."""
    starts = [d["id"] for d in of(events, "tool_start")]
    ends = [d["id"] for d in of(events, "tool_end")]
    assert sorted(starts) == sorted(ends) and len(set(ends)) == len(ends), (starts, ends)
    order = [(e["event"], e["data"].get("id")) for e in events if e["event"] in ("tool_start", "tool_end")]
    assert all(order.index(("tool_start", i)) < order.index(("tool_end", i)) for i in starts)


def sdk_client(handler):
    """The real anthropic.AsyncAnthropic, talking to `handler` instead of the network."""
    return anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=anthropic.DefaultAsyncHttpxClient(
        transport=httpx2.MockTransport(handler)))


def sse_body(evs) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in evs).encode()


def run_sdk(handler, **kw):
    async def collect():
        return [e async for e in run_turn(sdk_client(handler), settings=Settings(data=Path("/tmp")),
                                          registry=StubRegistry(), model="claude-opus-5", history=[],
                                          user_message=build_user_message("hi", [], None), **kw)]

    return asyncio.run(collect())


# ------------------------------------------------------------------ the happy path

def test_tool_use_round_trip():
    events, client, reg, user = turn([
        Reply([thinking("Plan: echo it."), text("Checking. "), tool_use("echo", {"x": 1}, id="t1")], "tool_use"),
        Reply([text("Done.")]),
    ])
    kinds = [e["event"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "done" and kinds[-2] == "history"
    assert of(events, "start") == [{"model": "claude-opus-5"}]
    assert "".join(d["text"] for d in of(events, "thinking")) == "Plan: echo it."
    assert "".join(d["text"] for d in of(events, "text")) == "Checking. Done."
    assert of(events, "tool_start") == [{"id": "t1", "name": "echo", "input": {"x": 1}, "server": False}]
    assert of(events, "tool_end") == [{"id": "t1", "name": "echo", "ok": True, "summary": "echo ok", "plots": []}]
    assert of(events, "source") == [{"title": "Doc", "url": "https://example.com/doc", "kind": "doc"}]
    assert reg.calls == [("echo", {"x": 1})]
    usage = of(events, "usage")
    assert len(usage) == 2 and usage[-1]["input_tokens"] > usage[0]["input_tokens"]
    assert set(usage[-1]) == {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}

    h = history(events)
    assert [m["role"] for m in h] == ["user", "assistant", "user", "assistant"]
    assert h[0] == user
    assert h[1]["content"][0] == {"type": "thinking", "thinking": "Plan: echo it.", "signature": "fake-signature"}
    assert h[1]["content"][2] == {"type": "tool_use", "id": "t1", "name": "echo", "input": {"x": 1}}
    assert h[2]["content"] == [{"type": "tool_result", "tool_use_id": "t1", "content": '{"echo": {"x": 1}}'}]
    assert h[3]["content"] == [{"type": "text", "text": "Done."}]
    assert no_nones(h)
    # what the loop sent is exactly what the browser will store and send back
    assert client.requests[1]["messages"] == h[:3]
    json.dumps(h)
    assert_chips_settle(events)


def test_history_round_trips_into_the_next_turn():
    events, *_ = turn([Reply([text("First.")])])
    first = history(events)
    events2, client2, _, user2 = turn([Reply([text("Second.")])], history=first, message="again")
    assert client2.requests[0]["messages"] == [*first, user2]
    assert history(events2) == [user2, {"role": "assistant", "content": [{"type": "text", "text": "Second."}]}]


def test_parallel_tools_one_result_message():
    t0 = time.monotonic()
    events, client, _, _ = turn([
        Reply([tool_use("slow", {"n": 1}, id="a"), tool_use("slow", {"n": 2}, id="b"),
               tool_use("boom", {}, id="c")], "tool_use"),
        Reply([text("ok")]),
    ])
    assert time.monotonic() - t0 < 0.55  # two 0.3 s tools ran concurrently
    results = history(events)[2]
    assert results["role"] == "user"
    assert [b["tool_use_id"] for b in results["content"]] == ["a", "b", "c"]  # request order, not finish order
    assert results["content"][2]["is_error"] is True and "is_error" not in results["content"][0]
    ends = {d["id"]: d for d in of(events, "tool_end")}
    assert ends["c"]["ok"] is False and ends["a"]["ok"] is True
    assert of(events, "tool_end")[0]["id"] == "c"  # reported as they finish
    assert len(of(events, "source")) == 1  # deduped per turn
    assert client.requests[1]["messages"][-1] == results
    assert_chips_settle(events)


# ------------------------------------------------------------------ request shape

def test_request_shape_and_stable_prefix():
    _, client, _, _ = turn([Reply([tool_use("echo", {}, id="t")], "tool_use"), Reply([text("ok")])])
    a, b = client.requests
    for r in (a, b):
        assert r["model"] == "claude-opus-5" and r["max_tokens"] == 64000
        assert r["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert r["output_config"] == {"effort": "high"} and r["cache_control"] == {"type": "ephemeral"}
        assert r["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert r["betas"] == [FALLBACK_BETA] and r["fallbacks"] == "default"
        assert not {"temperature", "top_p", "top_k"} & set(r)
    assert json.dumps(a["system"]) == json.dumps(b["system"]) and json.dumps(a["tools"]) == json.dumps(b["tools"])
    assert a["system"][0]["text"] == system_prompt(web_search=True, transcripts=False)


def test_no_fallback_beta_for_other_models():
    _, client, _, _ = turn([Reply([text("ok")])], model="claude-sonnet-5")
    assert "betas" not in client.requests[0] and "fallbacks" not in client.requests[0]
    # Fable 5.1 takes only the array form under another beta header: the scalar form would 400
    fable = request_params(Settings(data=Path("/tmp"), model="claude-fable-5-1", models=("claude-fable-5-1",)),
                           StubRegistry(), "claude-fable-5-1", [])
    assert "betas" not in fable and "fallbacks" not in fable


# ------------------------------------------------------------------ stop reasons

def test_pause_turn_resumes_without_extra_user_text():
    search = {"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "iflight nazgul"}}
    result = {"type": "web_search_tool_result", "tool_use_id": "srv1", "content": [
        {"type": "web_search_result", "url": "https://shop.example.com/nazgul", "title": "Nazgul", "encrypted_content": "e"},
        {"type": "web_search_result", "url": "https://review.example.com/n", "title": "Review", "encrypted_content": "f"}]}
    events, client, _, _ = turn([Reply([text("Searching. "), search, result], "pause_turn"), Reply([text("Found it.")])])
    assert len(client.requests) == 2
    second = client.requests[1]["messages"]
    assert second[-1]["role"] == "assistant" and second[-1]["content"][1]["type"] == "server_tool_use"
    assert of(events, "tool_start") == [{"id": "srv1", "name": "web_search", "input": {"query": "iflight nazgul"},
                                         "server": True}]
    assert of(events, "tool_end") == [{"id": "srv1", "name": "web_search", "ok": True, "summary": "2 web results",
                                       "plots": []}]
    assert [s["url"] for s in of(events, "source")] == ["https://shop.example.com/nazgul", "https://review.example.com/n"]
    assert {s["kind"] for s in of(events, "source")} == {"web"}
    assert [m["role"] for m in history(events)] == ["user", "assistant", "assistant"]
    assert_chips_settle(events)


def test_pause_turn_gives_up_after_the_cap_without_history():
    # a paused response ends in an unanswered server_tool_use: storing it could break the conversation
    search = {"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "q"}}
    events, client, _, _ = turn([Reply([text("."), search], "pause_turn")] * (MAX_CONTINUATIONS + 3))
    assert len(client.requests) == MAX_CONTINUATIONS + 1
    assert of(events, "error")[0]["code"] == "incomplete" and history(events) is None
    assert of(events, "tool_end") == [{"id": "srv1", "name": "web_search", "ok": False,
                                       "summary": "stopped at the step limit", "plots": []}]
    assert_chips_settle(events)


def test_step_limit_landing_on_a_pause_drops_the_turn():
    events, client, _, _ = turn([Reply([tool_use("echo", {})], "tool_use"), Reply([text(".")], "pause_turn")],
                                max_model_calls=2)
    assert len(client.requests) == 2 and of(events, "error")[0]["code"] == "incomplete" and history(events) is None


def test_web_search_error_is_a_failed_chip():
    search = {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": "q"}}
    err = {"type": "web_search_tool_result", "tool_use_id": "s",
           "content": {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}}
    events, *_ = turn([Reply([search, err, text("Couldn't search.")])])
    assert of(events, "tool_end")[0]["ok"] is False and "max_uses_exceeded" in of(events, "tool_end")[0]["summary"]


def test_refusal_is_an_error_without_history():
    events, *_ = turn([Reply([text("I can")], "refusal", stop_details={"type": "refusal", "category": "cyber"})])
    err = of(events, "error")
    assert err and err[0]["code"] == "refusal" and "cyber" in err[0]["message"]
    assert history(events) is None and events[-1]["event"] == "done"


def test_max_tokens_notice_and_dangling_tool_call_closed():
    events, _, reg, _ = turn([Reply([text("A very long"), tool_use("echo", {"x": 1}, id="cut")], "max_tokens")])
    assert any("cut off" in n["message"] for n in of(events, "notice"))
    h = history(events)
    assert [m["role"] for m in h] == ["user", "assistant", "user"]
    assert h[2]["content"][0]["tool_use_id"] == "cut" and h[2]["content"][0]["is_error"] is True
    # the chip announced when the block streamed is closed, not left spinning
    assert of(events, "tool_end") == [{"id": "cut", "name": "echo", "ok": False,
                                       "summary": "not run: the answer was cut off", "plots": []}]
    assert reg.calls == [] and events.index(next(e for e in events if e["event"] == "tool_end")) < len(events) - 2
    assert_chips_settle(events)


def test_a_failed_turn_closes_announced_calls():
    events, _, reg, _ = turn([Reply([tool_use("echo", {}, id="t"), text("more")],
                                    error_mid_stream=api_error(anthropic.InternalServerError, 500))])
    assert reg.calls == [] and history(events) is None
    assert of(events, "tool_end") == [{"id": "t", "name": "echo", "ok": False, "summary": "not run: the turn failed",
                                       "plots": []}]
    kinds = [e["event"] for e in events]
    assert kinds[-3:] == ["tool_end", "error", "done"]
    assert_chips_settle(events)


def test_step_limit():
    events, client, reg, _ = turn(lambda params: Reply([tool_use("echo", {})], "tool_use"), max_model_calls=4)
    assert len(client.requests) == 4 and len(reg.calls) == 4
    assert any("Stopped after 4 model calls" in n["message"] for n in of(events, "notice"))
    assert history(events)[-1]["content"][0]["type"] == "tool_result"


# ------------------------------------------------------------------ errors

@pytest.mark.parametrize("error,code,fragment", [
    (api_error(anthropic.AuthenticationError, 401), "auth_failed", "your API key"),
    (api_error(anthropic.PermissionDeniedError, 403), "permission_denied", "claude-opus-5"),
    (api_error(anthropic.NotFoundError, 404), "model_not_found", "claude-opus-5"),
    (api_error(anthropic.RateLimitError, 429, headers={"retry-after": "30"}), "rate_limited", "30 s"),
    (api_error(anthropic.BadRequestError, 400, {"type": "error", "error": {"type": "invalid_request_error",
                                                                          "message": "messages: bad order"}}),
     "bad_request", "messages: bad order"),
    (api_error(anthropic.InternalServerError, 500), "api_error", "500"),
    (api_error(anthropic.APIStatusError, 529), "overloaded", "overloaded"),
    (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")), "connection_error",
     "reach"),
])
def test_api_errors_map_to_error_events(error, code, fragment):
    events, *_ = turn([Reply(error=error)], byok=True)
    err = of(events, "error")
    assert err[0]["code"] == code and fragment in err[0]["message"]
    assert KEY not in json.dumps(events) and history(events) is None and events[-1]["event"] == "done"
    if code == "rate_limited":
        assert err[0]["retry_after"] == 30


def test_server_key_auth_error_blames_the_operator():
    events, *_ = turn([Reply(error=api_error(anthropic.AuthenticationError, 401))], byok=False)
    assert "server's API key" in of(events, "error")[0]["message"]


@pytest.mark.parametrize("error_type,code,fragment", [
    ("overloaded_error", "overloaded", "overloaded"),
    ("rate_limit_error", "rate_limited", "rate limit"),
    ("api_error", "api_error", "partway through the answer"),
])
def test_error_event_mid_stream(error_type, code, fragment):
    """The API reports a failure after the first bytes as an `error` event on a 200 stream;
    the SDK then raises the base APIStatusError (status 200), so the body's type decides."""
    def handler(request):
        body = json.loads(request.content)
        evs = raw_events(Reply([text("Partial answer that goes on")]), body["model"], len(body["messages"]))
        err = {"type": "error", "error": {"type": error_type, "message": "Overloaded"}}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               content=sse_body(evs[:3]) + f"event: error\ndata: {json.dumps(err)}\n\n".encode())

    events = run_sdk(handler)
    assert "".join(d["text"] for d in of(events, "text")) == "Partial answer that "  # the first delta
    err = of(events, "error")[0]
    assert err["code"] == code and fragment in err["message"].lower() and "(200)" not in err["message"]
    assert history(events) is None and events[-1]["event"] == "done"


def test_connection_dropped_mid_stream():
    class Dropped(httpx2.AsyncByteStream):
        def __init__(self, first):
            self.first = first

        async def __aiter__(self):
            yield self.first
            raise httpx2.RemoteProtocolError("peer closed connection without sending complete message body")

    def handler(request):
        body = json.loads(request.content)
        evs = raw_events(Reply([text("Partial answer")]), body["model"], len(body["messages"]))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=Dropped(sse_body(evs[:3])))

    events = run_sdk(handler)
    err = of(events, "error")[0]
    assert err["code"] == "connection_error" and "partway" in err["message"] and history(events) is None


def test_error_after_tools_drops_the_whole_turn():
    events, *_ = turn([Reply([tool_use("echo", {}, id="t")], "tool_use"),
                       Reply(error=api_error(anthropic.InternalServerError, 500))])
    assert of(events, "tool_end") and of(events, "error") and history(events) is None


# ------------------------------------------------------------------ fallbacks and history shape

FALLBACK = {"type": "fallback", "from": {"model": "claude-opus-5"}, "to": {"model": "claude-opus-4-8"},
            "trigger": {"type": "refusal", "category": "cyber"}}


def test_fallback_block_round_trips_with_its_alias():
    events, *_ = turn([Reply([FALLBACK, text("Answer from the fallback.")], model="claude-opus-4-8",
                             usage=fallback_usage("claude-opus-4-8"))])
    block = history(events)[1]["content"][0]
    assert block["type"] == "fallback" and block["from"] == {"model": "claude-opus-5"} and "from_" not in block
    notices = of(events, "notice")
    assert len(notices) == 1 and "claude-opus-4-8" in notices[0]["message"]


def test_sticky_fallback_without_block_still_noticed():
    # the served-by signal is usage.iterations, not the block (sticky-routed turns have none)
    events, *_ = turn([Reply([text("Served by the fallback.")], model="claude-opus-4-8",
                             usage=fallback_usage("claude-opus-4-8"))])
    expected = "claude-opus-5 declined this request, so claude-opus-4-8 answered it."
    assert [n["message"] for n in of(events, "notice")] == [expected]


def test_a_differently_spelled_model_id_is_not_a_fallback():
    events, *_ = turn([Reply([text("Same model.")], model="claude-opus-5-20260601")])
    assert of(events, "notice") == []


def test_echo_content_after_mid_output_fallback():
    blocks = [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "text", "text": "Partial"},
              {"type": "tool_use", "id": "x", "name": "echo", "input": {}},
              {"type": "server_tool_use", "id": "paired", "name": "web_search", "input": {}},
              {"type": "web_search_tool_result", "tool_use_id": "paired", "content": []},
              {"type": "server_tool_use", "id": "unpaired", "name": "web_search", "input": {}},
              FALLBACK, {"type": "thinking", "thinking": "u", "signature": "s2"}, {"type": "text", "text": "Rest"}]
    out = echo_content(blocks)
    assert [b.get("id") or b["type"] for b in out] == ["text", "paired", "web_search_tool_result", "fallback",
                                                       "thinking", "text"]
    assert echo_content(blocks[:2]) == blocks[:2]  # no fallback: unchanged


def test_tool_uses_before_a_fallback_are_not_run():
    events, _, reg, _ = turn([Reply([tool_use("echo", {}, id="declined"), FALLBACK, text("Answer.")],
                                         "end_turn", model="claude-opus-4-8")])
    assert reg.calls == [] and all(b["type"] != "tool_use" for b in history(events)[1]["content"])
    assert of(events, "tool_end") == [{"id": "declined", "name": "echo", "ok": False,
                                       "summary": "not run: another model took over this answer", "plots": []}]
    assert_chips_settle(events)


def test_null_citation_fields_survive_the_round_trip():
    """The request schema requires a web search citation's `title` and a document citation's
    `document_title`, nullable: history must echo the API's explicit nulls, not drop them."""
    cited = {"type": "text", "text": "Per the spec page.", "citations": [
        {"type": "web_search_result_location", "cited_text": "c", "encrypted_index": "e", "title": None,
         "url": "https://example.com/spec"},
        {"type": "char_location", "cited_text": "c", "document_index": 0, "document_title": None,
         "start_char_index": 0, "end_char_index": 1}]}
    events, *_ = turn([Reply([cited])])
    block = history(events)[1]["content"][0]
    assert block == cited
    assert "citations" not in turn([Reply([text("plain")])])[0][-2]["data"]["messages"][1]["content"][0]


# ------------------------------------------------------------------ the real SDK, mocked transport

def test_real_sdk_client_over_a_mocked_transport():
    """The same loop through anthropic.AsyncAnthropic: the SDK must accept the request shape
    (betas, fallbacks, top-level cache_control, output_config) and parse the API's SSE."""
    cited = {"type": "text", "text": "Answer.", "citations": [
        {"type": "web_search_result_location", "cited_text": "c", "encrypted_index": "e", "title": None,
         "url": "https://example.com/a"}]}
    replies = [Reply([thinking("plan"), tool_use("echo", {"q": "x"}, id="toolu_1")], "tool_use"),
               Reply([cited], usage=fallback_usage("claude-opus-4-8"))]
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        body = json.loads(request.content)
        evs = raw_events(replies[len(seen) - 1], body["model"], len(body["messages"]))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body(evs))

    events = run_sdk(handler)
    assert [e["event"] for e in events][-2:] == ["history", "done"] and not of(events, "error")
    first, second = (json.loads(r.content) for r in seen)
    assert seen[0].headers["x-api-key"] == KEY and FALLBACK_BETA in seen[0].headers["anthropic-beta"]
    assert first["fallbacks"] == "default" and first["cache_control"] == {"type": "ephemeral"}
    assert first["thinking"] == {"type": "adaptive", "display": "summarized"} and first["stream"] is True
    assert first["output_config"] == {"effort": "high"} and "betas" not in first
    assert second["messages"] == history(events)[:3]  # what we sent is what the browser stores
    assert "".join(d["text"] for d in of(events, "text")) == "Answer."
    assert history(events)[3]["content"] == [cited]  # the null title parsed by the real SDK, echoed back
    assert any("claude-opus-4-8 answered" in n["message"] for n in of(events, "notice"))


# ------------------------------------------------------------------ the user turn

def test_build_user_message():
    fid = "a" * 32
    m = build_user_message("why hot?", [{"file_id": fid, "name": "log\n<x>.bbl", "kind": "blackbox"}],
                           {"firmware": "betaflight", "version": "4.5"},
                           [{"name": "FC read (Web Serial)", "text": "# version\nset x = 1", "file_id": "b" * 32}])
    texts = [b["text"] for b in m["content"]]
    assert m["role"] == "user" and texts[0] == "why hot?"
    assert texts[1].startswith(f'<attachment kind="cli_text" name="FC read (Web Serial)" file_id="{"b" * 32}">')
    assert texts[2] == ("<context>\nSelected firmware: betaflight 4.5\nAttachments:\n"
                        f"- log x .bbl (kind: blackbox, file_id: {fid})\n</context>")
    assert build_user_message("hi", [], None) == {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    bad = build_user_message("hi", [], {"firmware": "px4", "version": "1.14"})
    assert len(bad["content"]) == 1
    sneaky = build_user_message("hi", [], {"firmware": "inav", "version": "../../x"})
    assert sneaky["content"][1]["text"] == "<context>\nSelected firmware: inav\n</context>"
    newline = build_user_message("hi", [], {"firmware": "inav", "version": "9\n"})
    assert newline["content"][1]["text"] == "<context>\nSelected firmware: inav\n</context>"
    # "200 KB" as the UI counts it (200 * 1024 bytes), with a pointer to the stored whole
    big = build_user_message("", [], None, [{"name": "dump", "text": "x" * (300 * 1024), "file_id": "c" * 32}])
    body = big["content"][0]["text"]
    assert len(big["content"]) == 1 and body.split("\n")[1] == "x" * (200 * 1024)
    assert "[truncated at 200 KB of 300 KB; analyze_cli_dump with the file_id reads all of it]" in body
    assert "x" * (200 * 1024) in build_user_message("", [], None, [{"name": "d", "text": "x" * (200 * 1024)}])[
        "content"][0]["text"]


def test_multi_log_blackbox_attachment_names_the_selected_log():
    fid = "d" * 32
    m = build_user_message("look at the punchout", [
        {"file_id": fid, "name": "multi.bbl", "kind": "blackbox", "log_count": 3, "log_index": 3},
        {"file_id": "e" * 32, "name": "one.bbl", "kind": "blackbox", "log_count": 1}], None)
    assert m["content"][1]["text"] == (
        "<context>\nAttachments:\n"
        f"- multi.bbl (kind: blackbox, file_id: {fid}, logs: 3, selected log_index: 3)\n"
        f"- one.bbl (kind: blackbox, file_id: {'e' * 32})\n</context>")
    # the demo script reads that line and passes the log on
    plan = demo_reply({"model": "claude-opus-5", "messages": [m]})
    calls = [b for b in plan.blocks if b["type"] == "tool_use" and b["name"] == "analyze_blackbox"]
    assert [c["input"] for c in calls] == [{"file_id": fid, "log_index": 3}, {"file_id": "e" * 32}]
    assert "selected log_index" in system_prompt()

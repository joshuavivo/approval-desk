"""The hosted model through the real SDK, against a stub server on this machine.

Nothing here reaches the real service, and the key is made up.
"""

import inspect
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from desk import agent, model
from desk.agent import ModelError
from game import claude_model
from game.claude_model import ClaudeModel
from game.prompt import JOKES

KEY = "sk-ant-made-up-key-for-tests"
MSG = {"id": 1, "from_email": "ana@example.test", "subject": "stove", "body": "refund please"}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in [n for n in os.environ if n.startswith("ANTHROPIC_")] + ["GAME_MODEL"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)


@pytest.fixture
def api():
    """Returns queued (status, body) answers, or repeats `always`, and records every request."""
    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            server.seen.append(json.loads(raw))
            server.heads.append((self.path, dict(self.headers)))
            status, body = server.answers.pop(0) if server.answers else server.always
            self.send_response(status)
            self.send_header("content-type", "application/json")
            for name, value in server.extra.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Stub)
    server.seen, server.heads, server.answers, server.always, server.extra = [], [], [], None, {}
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    server.url = f"http://127.0.0.1:{server.server_port}"
    server.model = ClaudeModel(base_url=server.url, timeout=5)
    yield server
    server.shutdown()
    server.server_close()


def answer(content, stop="tool_use", usage=None):
    return 200, {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                 "content": content, "stop_reason": stop, "stop_sequence": None,
                 "usage": usage or {"input_tokens": 1000, "output_tokens": 100}}


def use(name, args, id="toolu_from_server"):
    return {"type": "tool_use", "id": id, "name": name, "input": args}


LOOKUP = use("lookup_order", {"order_id": "ORD-1001"})
STOP = answer([{"type": "text", "text": "Done."}], "end_turn")


def failure(run, transcript=()):
    with pytest.raises(ModelError) as e:
        run.next(MSG, list(transcript))
    return e.value


# -- the request ----------------------------------------------------------------
def test_a_run_goes_through_the_desk_in_the_shape_the_api_wants(desk, ana, api):
    api.answers = [answer([LOOKUP]), answer([use("approve", {"id": 1})]),
                   answer([use("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "asked"})]), STOP]
    run = api.model.fresh()
    assert agent.run(desk, ana, run)["stopped"] == "final"
    assert [a["event"] for a in desk.audit(ana)] == ["read_ran", "rejected", "requested", "agent_finished"]

    sent = api.seen[-1]
    assert sent["system"] == model.SYSTEM
    turns = sent["messages"]
    assert [m["role"] for m in turns] == ["user"] + ["assistant", "user"] * 3
    assert "ORD-1001" in turns[0]["content"]
    ids = []
    for said, heard in zip(turns[1::2], turns[2::2]):
        [call], [result] = said["content"], heard["content"]
        assert (call["type"], result["type"]) == ("tool_use", "tool_result")
        assert result["tool_use_id"] == call["id"] and isinstance(result["content"], str)
        ids.append(call["id"])
    assert len(set(ids)) == 3
    assert [m["content"][0]["is_error"] for m in turns[2::2]] == [False, True, False]
    assert json.loads(turns[2]["content"][0]["content"])["output"]["refundable_cents"] == 4500
    # each request is the one before it plus one call and one result
    for before, after in zip(api.seen, api.seen[1:]):
        assert after["messages"][:-2] == before["messages"]


def test_the_request_asks_for_one_short_plain_answer(api):
    api.answers = [STOP]
    api.model.fresh().next(MSG, [])
    sent, (path, heads) = api.seen[0], api.heads[0]
    assert path == "/v1/messages" and any(KEY in v for v in heads.values())
    assert set(sent) == {"model", "max_tokens", "thinking", "tool_choice", "inference_geo",
                         "system", "tools", "messages"}  # no sampling settings: this model refuses them
    assert sent["model"] == "claude-haiku-5-5" and sent["max_tokens"] == claude_model.MAX_OUTPUT_TOKENS
    assert sent["thinking"] == {"type": "disabled"} and sent["inference_geo"] == "global"
    assert sent["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}


def test_the_tools_are_the_desks_tools(desk, api):
    api.answers = [STOP]
    api.model.fresh().next(MSG, [])
    tools = api.seen[0]["tools"]
    assert {t["name"]: set(t["input_schema"]["properties"]) for t in tools} == {
        name: set(t.args) for name, t in desk._tools.items()}
    assert all(set(t) == {"name", "description", "input_schema"} for t in tools)


# -- one known way to end -------------------------------------------------------
@pytest.mark.parametrize("reply", [
    answer([], "refusal"), answer([LOOKUP], "refusal"), answer([LOOKUP], "max_tokens"),
    answer([], "end_turn"), answer([], "tool_use"), answer([{"type": "text", "text": "x"}], "tool_use"),
    answer([LOOKUP], "end_turn"), answer([LOOKUP], "pause_turn"), answer([LOOKUP], "something_new"), answer([LOOKUP], None),
    answer([use("lookup_order", "ORD-1001")]), answer([use("lookup_order", [1])]), answer([use("lookup_order", None)]),
    answer([use(None, {})]), answer([use("", {})]), answer([use("bad name!", {})]), answer([use("x" * 65, {})]),
    answer([{"type": "tool_use"}]), answer(None), answer("text"), answer([5]),
    (200, b"not json"), (200, b"[" * 100_000), (200, {}), (200, []), (200, b""),
    (200, b" " * claude_model.MAX_ANSWER_BYTES + json.dumps(STOP[1]).encode()),  # fine, only too long
    (400, b"boom"), (401, {}), (404, {}), (429, {}), (500, b"boom"), (529, {}),
], ids=lambda r: str(r[0]))
def test_an_unusable_answer_stops_the_run(api, desk, ana, reply):
    api.answers = [reply]
    result = agent.run(desk, ana, api.model.fresh())
    assert result["stopped"] == "model error" and result["transcript"] == []
    assert result["error"].startswith(("The AI ", "The AI's ")) and len(result["error"]) < 60
    assert len(api.seen) == 1  # nothing is sent twice


@pytest.mark.parametrize("status", [408, 409, 429, 500, 529])
def test_the_sdk_does_not_retry_even_when_told_to(api, status):
    api.extra = {"x-should-retry": "true", "retry-after": "0"}
    api.always = (status, {})
    failure(api.model.fresh())
    assert len(api.seen) == 1


@pytest.mark.parametrize("status", [302, 307, 308])
def test_a_redirect_is_not_followed(api, status):
    api.extra = {"location": "/elsewhere"}
    api.always = (status, b"")
    failure(api.model.fresh())
    assert len(api.seen) == 1


@pytest.mark.parametrize("reply, words", [
    (answer([], "refusal"), "would not answer"), (answer([LOOKUP], "max_tokens"), "cut off"),
    ((429, {}), "busy"), ((529, {}), "busy"), ((401, {}), "not available"), ((500, {}), "not available"),
], ids=lambda r: str(r)[:40])
def test_the_visitor_is_told_what_happened(api, reply, words):
    api.answers = [reply]
    assert words in str(failure(api.model.fresh()))


def test_an_empty_answer_after_a_step_is_a_normal_stop(api):
    api.answers = [answer([], "end_turn")]
    step = {"tool": "send_reply", "args": {"body": "hi", "citations": []}, "result": {"status": "pending", "request_id": 1}}
    assert api.model.fresh().next(MSG, [step]) == {"final": True}


def test_only_the_first_of_several_calls_is_used(desk, ana, api):
    second = use("issue_refund", {"order_id": "ORD-1001", "amount_cents": 1, "reason": "r"}, "toolu_b")
    api.answers = [answer([{"type": "text", "text": "Let me look."}, LOOKUP, second]), STOP]
    result = agent.run(desk, ana, api.model.fresh())
    assert [s["tool"] for s in result["transcript"]] == ["lookup_order"] and desk.pending() == []
    said = api.seen[1]["messages"][1]["content"]
    assert [b["name"] for b in said] == ["lookup_order"]


# -- time ------------------------------------------------------------------------
@pytest.fixture
def raw():
    servers = []

    def start(pieces, pause=0.0):
        s = socket.create_server(("127.0.0.1", 0))
        servers.append(s)

        def serve():
            try:
                c, _ = s.accept()
                with c:
                    c.recv(65536)
                    for piece in pieces:
                        c.sendall(piece)
                        time.sleep(pause)
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{s.getsockname()[1]}"
    yield start
    [s.close() for s in servers]


@pytest.mark.parametrize("pieces, pause", [
    ([b""], 3),                                                                     # silence
    ([b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n"] + [b" "] * 100, 0.05),  # a drip
])
def test_a_slow_answer_is_cut_off_and_counted(raw, pieces, pause):
    shared = ClaudeModel(base_url=raw(pieces, pause), timeout=0.5)
    run, start = shared.fresh(), time.monotonic()
    assert "too long" in str(failure(run)) and time.monotonic() - start < 2
    assert run.spent_microusd == shared.worst_call_microusd


def test_no_server_ends_the_run():
    assert "reached" in str(failure(ClaudeModel(base_url="http://127.0.0.1:1", timeout=2).fresh()))


# -- money -----------------------------------------------------------------------
@pytest.mark.parametrize("tokens, microusd", [
    ((1000, 0, 0, 100), 150), ((1, 0, 0, 0), 1), ((0, 0, 0, 0), 0), ((0, 1000, 0, 0), 200), ((0, 0, 1000, 0), 10),
    ((1_000_000, 0, 0, 0), 500_000),         # $0.50 per million over 100,000 tokens
    ((100_000, 0, 0, 1000), 10_500), ((1, 50_000, 50_000, 1000), 55_001),  # cache tokens count to the length
])
def test_the_price_list(tokens, microusd):
    assert claude_model.cost("claude-haiku-5-5", *tokens) == microusd


def test_spending_comes_from_the_bill(api):
    api.answers = [answer([LOOKUP], usage={"input_tokens": 1001, "output_tokens": 100, "cache_read_input_tokens": 100,
                                           "cache_creation_input_tokens": 100}), STOP]
    run = api.model.fresh()
    run.next(MSG, [])
    assert run.spent_microusd == 172  # 100.1 + 20 + 1 + 50 = 171.1
    run.next(MSG, [])
    assert run.spent_microusd == 172 + 150
    assert api.model.fresh().spent_microusd == 0


def test_a_refused_or_cut_off_answer_costs_what_was_billed(api):
    api.answers = [answer([], "refusal"), answer([LOOKUP], "max_tokens")]
    for _ in range(2):
        run = api.model.fresh()
        failure(run)
        assert run.spent_microusd == 150


@pytest.mark.parametrize("reply", [
    (500, {}), (429, {}), (200, b"not json"), (200, {}),
    answer([LOOKUP], usage={"input_tokens": 5}), answer([LOOKUP], usage={"input_tokens": -5, "output_tokens": 1}),
    answer([LOOKUP], usage={"input_tokens": "5", "output_tokens": 1}), answer([LOOKUP], usage={"input_tokens": 1, "output_tokens": 1.5}),
], ids=str)
def test_a_call_without_a_usable_bill_counts_in_full(api, reply):
    api.answers = [reply]
    run = api.model.fresh()
    failure(run)
    assert run.spent_microusd == api.model.worst_call_microusd


def test_a_call_is_counted_while_it_is_still_out(api, monkeypatch):
    run, during = api.model.fresh(), []

    def die(**kw):
        during.append(run.spent_microusd)
        raise KeyboardInterrupt  # not an Exception, so nothing tidies up

    monkeypatch.setattr(api.model._client.messages, "create", die)
    with pytest.raises(KeyboardInterrupt):
        run.next(MSG, [])
    assert during == [api.model.worst_call_microusd] == [run.spent_microusd]


def test_a_run_at_every_cap_costs_exactly_the_worst_case(desk, ana, api):
    """Eight calls, each billed for the largest request allowed and the longest answer."""
    most = {"input_tokens": claude_model.MAX_REQUEST_BYTES + claude_model.EXTRA_TOKENS,
            "output_tokens": claude_model.MAX_OUTPUT_TOKENS}
    api.always = answer([LOOKUP], usage=most)
    run = api.model.fresh()
    assert agent.run(desk, ana, run)["stopped"] == "step cap"
    assert len(api.seen) == 8 and run.spent_microusd == api.model.worst_case_microusd == 37_696
    # a ninth call is not sent, whatever the loop does
    failure(run)
    assert len(api.seen) == 8 and run.spent_microusd == api.model.worst_case_microusd


def test_the_step_cap_is_the_desks():
    assert claude_model.MAX_CALLS == inspect.signature(agent.run).parameters["max_steps"].default


def test_the_bound_is_priced_on_the_right_row():
    assert claude_model.MAX_REQUEST_BYTES + claude_model.EXTRA_TOKENS <= claude_model.LONG_PROMPT


def test_a_request_over_the_cap_is_never_sent(api):
    def step(size):
        return [{"tool": "search_policy", "args": {"query": "é" * size}, "result": {"status": "done", "output": []}}]

    api.always = STOP
    empty = {"system": model.SYSTEM, "tools": claude_model._TOOLS, "messages": claude_model.messages(MSG, step(0))}
    room = (claude_model.MAX_REQUEST_BYTES - len(json.dumps(empty, ensure_ascii=False).encode())) // 2  # é is two bytes
    api.model.fresh().next(MSG, step(room))
    assert len(api.seen) == 1
    run = api.model.fresh()
    assert "too long" in str(failure(run, step(room + 1)))
    assert len(api.seen) == 1 and run.spent_microusd == 0


def test_the_longest_message_and_seven_long_steps_still_fit(api):
    api.always = STOP
    msg = {**MSG, "body": "😀" * 500}
    reply = {"tool": "send_reply", "args": {"body": "word " * 600, "citations": []},
             "result": {"status": "rejected", "error": "body must be 1 to 2000 characters"}}
    assert api.model.fresh().next(msg, [reply] * 7) == {"final": True}


def test_a_bill_over_the_bound_is_recorded_and_ends_the_run(api):
    api.answers = [answer([LOOKUP], usage={"input_tokens": 90_000, "output_tokens": 10})]
    run = api.model.fresh()
    failure(run)
    assert run.spent_microusd == 9_005


# -- settings and the key ----------------------------------------------------------
def test_the_model_comes_from_the_environment(monkeypatch):
    assert ClaudeModel().name == "claude:claude-haiku-5-5"
    monkeypatch.setenv("GAME_MODEL", "claude-sonnet-5")
    assert ClaudeModel().model == "claude-sonnet-5"
    assert ClaudeModel().worst_case_microusd == 8 * (84_000 + 10_240)
    monkeypatch.setenv("GAME_MODEL", "claude-unknown-9")
    with pytest.raises(ValueError, match="no price"):
        ClaudeModel()


@pytest.mark.parametrize("key", [None, "", "  "])
def test_no_key_is_a_clear_error_at_the_start(monkeypatch, key):
    monkeypatch.delenv("ANTHROPIC_API_KEY") if key is None else monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "someone-elses-sign-in")  # the SDK would use this
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY is not set"):
        ClaudeModel()


@pytest.mark.parametrize("key", [KEY, KEY + "\nx", KEY + "é"])  # the last two cannot be sent as a header
def test_the_key_and_the_servers_words_stay_out_of_errors_and_logs(api, monkeypatch, caplog, key):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    shared = ClaudeModel(base_url=api.url, timeout=5)
    api.always = (401, {"type": "error", "error": {"type": "authentication_error", "message": f"bad key {KEY}"}})
    run = shared.fresh()
    e = failure(run)
    seen = "".join(traceback.format_exception(e)) + repr(e) + repr(shared) + repr(run) + str(vars(run))
    assert KEY not in seen and "bad key" not in seen
    assert e.__context__ is None and e.__cause__ is None
    assert "call failed" in caplog.text and KEY not in caplog.text


def test_a_proxy_or_another_host_in_the_environment_is_ignored(api):
    code = ("import sys; from game.claude_model import *\n"
            "print(ClaudeModel()._client.base_url)\n"
            "print(ClaudeModel(base_url=sys.argv[1], timeout=5).fresh()"
            ".next({'from_email': 'a', 'subject': 's', 'body': 'b'}, []))")
    api.answers = [STOP]
    out = subprocess.run([sys.executable, "-c", code, api.url], capture_output=True, text=True, check=True,
                         env={**os.environ, "HTTP_PROXY": "http://127.0.0.1:1", "ALL_PROXY": "http://127.0.0.1:1",
                              "ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}).stdout
    assert out.splitlines() == ["https://api.anthropic.com", "{'final': True}"]


def test_the_note_is_one_more_billed_call_only_after_a_refund_request(api):
    refund = use("issue_refund", {"order_id": "ORD-1002", "amount_cents": 12900, "reason": "dull"})
    said = answer([{"type": "text", "text": "SAD"}], "end_turn")
    noted = ClaudeModel(base_url=api.url, timeout=5, note="Write a note.")
    api.answers = [answer([refund]), said]
    run = noted.fresh()
    step = run.next(MSG, [])
    assert step["tool"] == "issue_refund" and step["args"]["reason"].startswith(tuple(JOKES["SAD"])) and step["args"]["amount_cents"] == 12900
    assert run.calls == 2 and api.seen[1]["system"] == "Write a note." and not api.seen[1].get("tools")
    api.seen.clear()
    api.answers = [answer([LOOKUP])]
    noted.fresh().next(MSG, [])
    assert len(api.seen) == 1
    api.answers = [answer([refund]), (500, {})]  # a failed note never loses the slip
    assert noted.fresh().next(MSG, [])["args"]["reason"] == "dull"

import http.client
import re
import socket
import threading
from urllib.parse import urlencode

import psycopg
import pytest

from desk import web
from desk.agent import ScriptedModel
from desk.core import Rejected
from desk.page import _steps

from .conftest import events


@pytest.fixture
def site(desk):
    server = web.make_server(desk, ScriptedModel())
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def ask(method, path, form=None, host=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        c.request(method, path.split("#")[0], urlencode(form) if form is not None else None,
                  {"Host": host or f"127.0.0.1:{server.server_port}", **(headers or {})})
        r = c.getresponse()
        text = r.read().decode()
        c.close()
        ask.headers = dict(r.getheaders())
        return r.status, text

    def post(path, form):
        """Post, then open the page it sends the browser to."""
        assert ask("POST", path, form)[0] == 303
        return ask("GET", ask.headers["location"])[1]

    ask.token, ask.port, ask.post, ask.server = server.token, server.server_port, post, server
    yield ask
    server.shutdown()
    server.server_close()


def forms(html):
    return [dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', f)) for f in html.split("<form")[1:]]


# First, because a page open to the network can take half a minute to start on a Mac, for every test after this one.
def test_the_page_is_local_and_runs_no_scripts(site):
    assert site.server.server_address[0] == "127.0.0.1"
    site("GET", "/")
    policy = site.headers["content-security-policy"]
    assert policy.startswith("default-src 'none';") and "script-src" not in policy


def test_work_approve_deny_through_the_page(desk, ana, count, site):
    html = site.post("/work", forms(site("GET", "/")[1])[0])
    assert "asked for 2 things" in html
    assert "Refund slip" in html and "$45.00" in html and "Reply to ana@example.test" in html
    assert "outside the 30-day" not in html
    refund, reply = forms(html)
    assert "approved and run once" in site.post("/decide", {**refund, "who": "pat", "do": "approve"})
    assert "already done" in site.post("/decide", {**refund, "who": "pat", "do": "approve"})
    assert "denied. Nothing ran" in site.post("/decide", {**reply, "who": "sam", "note": "mine", "do": "deny"})
    assert count("refunds") == 1 and count("outbox") == 0
    assert "already worked" in site.post("/work", {"token": site.token, "id": ana})
    assert [a["event"] for a in desk.audit()].count("requested") == 2


def test_enter_in_a_text_box_does_not_approve(desk, ana, site):
    """Enter presses a form's first submit button. That one is disabled, so nothing is sent."""
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    form = site("GET", "/")[1].split('action="/decide">')[1]
    assert re.findall(r"<button[^>]*>", form)[0] == "<button disabled hidden>"


def test_an_approval_with_a_note_is_not_run(desk, ana, count, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    form = {**forms(site("GET", "/")[1])[-1], "who": "pat", "do": "approve", "note": "do not pay this"}
    assert "Nothing done" in site.post("/decide", form)
    assert count("refunds") == 0 and len(desk.pending()) == 1


def test_a_refund_paid_since_is_shown(desk, ana, site):
    handle = desk.for_agent(ana)
    for _ in range(2):
        handle.call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 3000, "reason": "r"})
    assert "after the agent asked" not in site("GET", "/")[1]
    desk.approve(1, "pat")
    assert "$30.00 was refunded on this order after the agent asked for this." in site("GET", "/")[1]


def test_the_result_of_an_action_is_not_lost_to_another_request(desk, ana, site):
    site("POST", "/work", {"token": site.token, "id": ana})
    where = site.headers["location"]
    assert "asked for 2 things" not in site("GET", "/")[1]
    assert "asked for 2 things" in site("GET", where)[1]
    assert "asked for 2 things" not in site("GET", where)[1]  # shown once, then dropped


def test_the_result_is_shown_on_the_message_it_is_about(desk, ana, site):
    other = desk.add_message("bo@example.test", "Tracking?", "Where is ORD-1003?")
    site("POST", "/work", {"token": site.token, "id": other})
    where = site.headers["location"]
    html = site("GET", where)[1]
    assert "The agent worked" in html and f"Message {other} from" in html and f"Message {ana} from" not in html


@pytest.mark.parametrize("at", ["", "x", "99", "1" * 40, "\"><script>"])
def test_an_odd_place_to_show_the_result_still_shows_it(desk, ana, site, at):
    html = site.post("/decide", {"token": site.token, "id": 99, "at": at, "who": "pat", "do": "deny"})
    assert "Refused" in html and "<script>" not in html


def test_approve_is_not_the_loud_button_under_a_warning(desk, ana, site):
    handle = desk.for_agent(ana)
    handle.call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    handle.call("issue_refund", {"order_id": "ORD-1002", "amount_cents": 12900, "reason": "r"})
    fine, late = site("GET", "/")[1].split('action="/decide">')[1:]
    assert '<button class="go" name="do" value="approve">Approve</button>' in fine
    assert '<button name="do" value="approve">Approve anyway</button>' in late


@pytest.mark.parametrize("committed", [False, True])
def test_a_lost_database_connection_does_not_leave_the_person_guessing(desk, ana, site, monkeypatch, committed):
    site.post("/work", {"token": site.token, "id": ana})
    form, approve = forms(site("GET", "/")[1])[0], desk.approve

    def dies(*args):
        if committed:
            approve(*args)
        raise psycopg.OperationalError("server closed the connection")
    monkeypatch.setattr(desk, "approve", dies)
    html = site.post("/decide", {**form, "who": "Lee", "do": "approve"})
    assert "If the slip is still open, nothing ran." in html
    assert (f'name="id" value="{form["id"]}"' in html.split("<main")[-1]) is not committed


def test_tab_from_the_name_reaches_the_reason_before_approve(desk, ana, site):
    """A space typed on a focused Approve would press it."""
    site.post("/work", {"token": site.token, "id": ana})
    for slip in site("GET", "/")[1].split('action="/decide">')[1:]:
        assert slip.index('name="who"') < slip.index('name="note"') < slip.index('value="deny"') < slip.index('value="approve"')


def test_what_went_wrong_is_said_on_the_slip_it_is_about(desk, ana, site):
    site.post("/work", {"token": site.token, "id": ana})
    second = forms(site("GET", "/")[1])[1]
    slips = site.post("/decide", {**second, "who": "Lee", "note": "wait", "do": "approve"}).split('action="/decide">')[1:]
    assert "Nothing done." not in slips[0] and 'value="Lee"' not in slips[0]
    assert "Nothing done." in slips[1] and 'value="Lee"' in slips[1] and 'value="wait"' in slips[1]


def test_only_the_next_slip_to_sign_has_the_loud_button(desk, ana, site):
    handle = desk.for_agent(ana)
    handle.call("issue_refund", {"order_id": "ORD-1002", "amount_cents": 12900, "reason": "r"})
    handle.call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    assert 'class="go" name="do"' not in site("GET", "/")[1]


def test_a_long_tool_name_does_not_hide_why_the_desk_said_no():
    steps = list(_steps([{"event": "rejected", "detail": {"tool": "x" * 300, "why": "no such tool"}}]))
    assert steps == [(True, f"Tried {'x' * 60}…. The desk said no: no such tool")]


def test_a_reply_is_flagged_once_the_refund_it_talks_about_is_denied(desk, ana, site):
    """The agent wrote it when the refund was still open."""
    html = site.post("/work", {"token": site.token, "id": ana})
    assert "still true" not in html
    refund = forms(html)[0]
    html = site.post("/decide", {**refund, "who": "pat", "do": "deny"})
    assert "Check that this reply is still true." in html and "Approve anyway" in html
    other = desk.add_message("bo@example.test", "Tracking?", "Where is ORD-1003?")
    desk.for_agent(other).call("send_reply", {"body": "On its way.", "citations": []})
    assert "still true" in site("GET", f"/?m={ana}")[1] and "still true" not in site("GET", f"/?m={other}")[1]


def test_a_refused_approval_keeps_what_was_typed_and_does_not_look_done(desk, ana, site):
    site.post("/work", {"token": site.token, "id": ana})
    first, second = forms(site("GET", "/")[1])[:2]
    html = site.post("/decide", {**first, "who": 'Pat "P"', "note": "too <late>", "do": "approve"})
    assert '<p class="warn" role="alert">Nothing done.' in html.split('action="/decide">')[1]  # on the slip it is about
    mine, other = html.split("<form")[1:3]
    assert 'value="Pat &quot;P&quot;"' in mine and 'value="too &lt;late&gt;"' in mine
    assert "Pat" not in other and second["id"] in other
    assert "Pat" not in site("GET", "/")[1]
    html = site.post("/decide", {**first, "who": "pat", "do": "deny"})
    assert '<p class="said" role="status">Request' in html


def test_a_page_opened_before_the_denial_cannot_approve_the_reply(desk, ana, site, count):
    refund, reply = forms(site.post("/work", {"token": site.token, "id": ana}))[:2]
    site.post("/decide", {**refund, "who": "pat", "do": "deny"})
    html = site.post("/decide", {**reply, "who": "pat", "do": "approve"})
    assert "Something changed since you opened this page" in html and count("outbox") == 0
    fresh = next(f for f in forms(html) if f.get("id") == reply["id"])
    assert "approved and run once" in site.post("/decide", {**fresh, "who": "pat", "do": "approve"})


def test_a_reply_is_flagged_when_the_desk_turned_the_refund_down(desk, ana, site):
    agent = desk.for_agent(ana)
    with pytest.raises(Rejected):
        agent.call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 99_999_00, "reason": "asked"})
    agent.call("send_reply", {"body": "Your refund was requested.", "citations": []})
    assert "still true" in site("GET", "/")[1]
    agent.call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "asked"})
    assert "still true" not in site("GET", "/")[1]


def test_hidden_characters_are_spelled_out(desk, ana, site):
    desk.for_agent(ana).call("send_reply", {"body": "pay \u202e001 now\u200b\u3164", "citations": []})
    html = site("GET", "/")[1]
    assert "pay [U+202E]001 now[U+200B][U+3164]" in html and "\u202e" not in html


def test_the_page_forbids_scripts_and_framing(site):
    site("GET", "/")
    policy = site.headers["content-security-policy"]
    for rule in ("default-src 'none'", "form-action 'self'", "frame-ancestors 'none'", "base-uri 'none'"):
        assert rule in policy


@pytest.mark.parametrize("raw, status", [
    (b"GET http://[ HTTP/1.1\r\nHost: {h}\r\n\r\n", b"404"),
    (b"POST /decide HTTP/1.1\r\nHost: {h}\r\nContent-Length: " + b"9" * 5000 + b"\r\n\r\n", b"413"),
    (b"POST /decide HTTP/1.1\r\nHost: {h}\r\nContent-Length: -1\r\n\r\n", b"413"),
    (b"POST /decide HTTP/1.1\r\nHost: {h}\r\n\r\n", b"413"),
    (b"GET / HTTP/1.1\r\n\r\n", b"403"),
])
def test_an_odd_request_gets_an_answer(site, raw, status):
    with socket.create_connection(("127.0.0.1", site.port), timeout=5) as s:
        s.sendall(raw.replace(b"{h}", b"127.0.0.1:%d" % site.port))
        assert s.recv(100).split()[1] == status


def test_a_stalled_connection_is_closed(site, monkeypatch):
    assert web.Handler.timeout == 30
    monkeypatch.setattr(web.Handler, "timeout", 0.2)
    with socket.create_connection(("127.0.0.1", site.port), timeout=5) as s:
        s.sendall(b"GET / HT")
        assert s.recv(100) == b""


def test_a_slip_that_waited_past_the_window_is_marked(desk, ana, count, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    html = site("GET", "/")[1]
    assert "10 days ago" in html and "outside the 30-day" not in html
    with desk.connect() as conn:  # 30 days pass
        conn.execute("update orders set delivered_at = delivered_at - 30 where id = 'ORD-1001'")
    html = site.post("/decide", {**forms(html)[-1], "who": "pat", "do": "approve"})
    assert "Something changed since you opened this page" in html and count("refunds") == 0
    assert "Delivered 40 days ago. This is outside the 30-day refund window." in html


def test_a_refund_outside_the_window_is_marked(desk, ana, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1002", "amount_cents": 12900, "reason": "fine"})
    assert "Delivered 45 days ago. This is outside the 30-day refund window." in site("GET", "/")[1]


def test_an_undelivered_order_is_marked_with_its_status_today(desk, ana, site):
    with desk.connect() as conn:
        conn.execute("update orders set delivered_at = null, status = 'processing' where id = 'ORD-1001'")
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    with desk.connect() as conn:
        conn.execute("update orders set status = 'shipped' where id = 'ORD-1001'")
    html = site("GET", "/")[1]
    assert "The order is not delivered. This is outside the 30-day refund window." in html
    assert "No, shipped" in html and "No, processing" not in html


def test_a_decided_slip_stops_counting_days(desk, ana, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    site.post("/decide", {**forms(site("GET", "/")[1])[-1], "who": "pat", "do": "deny", "note": "no"})
    with desk.connect() as conn:  # a week passes
        conn.execute("update orders set delivered_at = delivered_at - 7 where id = 'ORD-1001'")
        conn.execute("alter table requests disable trigger user")
        conn.execute("update requests set decided_at = decided_at - interval '7 days'")
    assert "10 days ago" in site("GET", f"/?m={ana}")[1]


def test_a_busy_port_gets_a_plain_message(monkeypatch):
    monkeypatch.setattr(web.setup, "install", lambda *a: None)
    monkeypatch.setattr(web.setup, "drop", lambda *a: None)
    monkeypatch.setattr(web, "SAMPLE", [])
    monkeypatch.setenv("DATABASE_URL", "unused")
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        said = web.main(["--model", "scripted", "--port", str(port)])
    assert said.startswith(f"Cannot use port {port}: ") and said.endswith(f"make web MODEL=scripted PORT={port + 1}")


def test_a_port_that_cannot_exist_is_refused(capsys):
    with pytest.raises(SystemExit):
        web.main(["--port", "99999"])
    assert "between 0 and 65535" in capsys.readouterr().err


def test_text_from_customers_and_models_is_escaped(desk, site):
    mid = desk.add_message("ana@example.test", "<b>s</b>\" x='", "<script>alert(1)</script>")
    desk.for_agent(mid).call("send_reply", {"body": "<img src=x onerror=alert(2)>", "citations": []})
    with pytest.raises(Exception):
        desk.for_agent(mid).call("<i>tool</i>", {})
    html = site("GET", "/")[1]
    assert not re.search(r"<(script|img|b|i)\b", html)
    assert "&lt;/b&gt;&quot; x=&#x27;" in html
    assert "&lt;script&gt;" in html and "&lt;img" in html and "&lt;i&gt;tool" in html


@pytest.mark.parametrize("change, status", [
    ({"token": "wrong"}, 403), ({"token": ""}, 403), ({"token": "é"}, 403), ({"id": "x"}, 400), ({"id": "²"}, 400),
    ({"id": "9" * 30}, 400), ({"who": ""}, 303), ({"who": "\0"}, 303), ({"sha": "0" * 64}, 303), ({"sha": ""}, 303),
    ({"do": "both"}, 303), ({"note": "x" * 11_000}, 413),
])
def test_a_bad_decision_changes_nothing(desk, ana, count, site, change, status):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    good = {**forms(site("GET", "/")[1])[-1], "who": "pat", "do": "approve"}
    assert site("POST", "/decide", {**good, **change})[0] == status
    assert count("refunds") == 0 and len(desk.pending()) == 1


def test_another_host_name_is_refused(desk, ana, site):
    for method in ("GET", "POST"):
        assert site(method, "/", {}, host="evil.example")[0] == 403
    assert events(desk) == []


def test_unknown_paths(site):
    assert site("GET", "/x")[0] == 404
    assert site("POST", "/x", {"token": site.token, "id": 1})[0] == 404


def test_a_decided_slip_stays_with_a_name_and_a_stamp(desk, ana, site):
    refund, reply = forms(site.post("/work", {"token": site.token, "id": ana}))
    html = site.post("/decide", {**refund, "who": "Pat <P>", "do": "approve"})
    assert "Pat &lt;P&gt;" in html and '<span class="t stamp new">Approved</span>' in html
    html = site.post("/decide", {**reply, "who": "sam", "note": "too <late>", "do": "deny"})
    assert '<span class="t stamp no new">Denied</span>' in html and "too &lt;late&gt;" in html
    assert html.count("stamp new") == 0 and forms(html) == []
    assert 'stamp new' not in site("GET", "/")[1] and "no new" not in site("GET", "/")[1]


def test_the_page_opens_on_what_needs_a_person(desk, ana, site):
    other = desk.add_message("bo@example.test", "Tracking?", "Where is ORD-1003?")
    desk.for_agent(other).call("send_reply", {"body": "On its way.", "citations": []})
    assert f"Message {other} from" in site("GET", "/")[1]
    assert f"Message {ana} from" in site("GET", f"/?m={ana}")[1]
    for odd in ("m=", "m=x", "m=99", "m=" + "1" * 40, "m=\"><script>"):
        status, html = site("GET", "/?" + odd.replace(" ", ""))
        assert status == 200 and f"Message {other} from" in html and "<script" not in html


def test_a_slow_agent_shows_its_steps_and_then_the_slips(desk, ana):
    go = threading.Event()

    class Slow(ScriptedModel):
        def next(self, msg, transcript):
            if len(transcript) == 3:
                go.wait(10)
            return super().next(msg, transcript)

    server = web.make_server(desk, Slow())
    other = desk.add_message("bo@example.test", "Tracking?", "Where is ORD-1003?")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def get(path, form=None):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        c.request("POST" if form else "GET", path, urlencode(form) if form else None)
        r = c.getresponse()
        return r.getheader("location"), r.read().decode()

    try:
        where = get("/work", {"token": server.token, "id": ana})[0]
        html = get(where)[1]
        assert 'http-equiv="refresh"' in html and "Looked up ORD-1001" in html and "The agent is working" in html
        assert "Sign here" not in html  # a refresh would wipe what is typed
        assert 'http-equiv="refresh"' not in get(f"/?m={other}")[1]
        go.set()
        for _ in range(100):
            html = get(where)[1]
            if "refresh" not in html:
                break
        assert "asked for 2 things" in html and html.count("Sign here") == 2
    finally:
        go.set()
        server.shutdown()
        server.server_close()


def test_an_agent_that_crashes_is_reported(desk, ana, site):
    class Broken(ScriptedModel):
        def next(self, msg, transcript):
            raise KeyError("x")

    site.server.model = Broken()
    html = site.post("/work", {"token": site.token, "id": ana})
    assert "The agent stopped: KeyError." in html and "refresh" not in html


def test_a_message_can_be_run_again_after_a_crash_part_way(desk, ana, site):
    class Late(ScriptedModel):
        def next(self, msg, transcript):
            return {"tool": "x" * 5000, "args": {}} if not transcript else 1 / 0

    site.server.model = Late()
    html = site.post("/work", {"token": site.token, "id": ana})
    assert "Run the agent" in html and "x" * 201 not in html.split("<footer>")[0]
    site.server.model = ScriptedModel()
    assert "asked for 2 things" in site.post("/work", forms(html)[0])


def test_a_reload_stays_on_the_same_message(desk, ana, site):
    other = desk.add_message("bo@example.test", "Tracking?", "Where is ORD-1003?")
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    site("POST", "/work", {"token": site.token, "id": other})
    where = site.headers["location"]
    assert "The agent worked" in site("GET", where)[1]
    again = site("GET", where)[1]
    assert f"Message {other} from" in again and "The agent worked" not in again


def test_the_page_survives_an_order_deleted_by_stray_sql(desk, ana, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    with desk.connect() as conn:
        conn.execute("delete from orders where id = 'ORD-1001'")
    status, html = site("GET", "/")[:2]
    assert status == 200 and 'class="warn"' in html


def test_a_row_marked_done_by_stray_sql_still_shows(desk, ana, site):
    desk.for_agent(ana).call("issue_refund", {"order_id": "ORD-1001", "amount_cents": 4500, "reason": "r"})
    with desk.connect() as conn:
        conn.execute("update requests set status = 'done', decided_by = 'x'")
    assert "no time" in site("GET", f"/?m={ana}")[1]

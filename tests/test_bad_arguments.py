"""A model can put anything in a call. It must get a refusal, and the log must record it."""

from decimal import Decimal

import pytest

from desk.core import Rejected

from .conftest import events

def nested(depth):
    value = []
    for _ in range(depth):
        value = [value]
    return value

BAD = {
    "NUL in a read": ("lookup_order", {"order_id": "ORD\x00"}),
    "NUL in a search": ("search_policy", {"query": "refund\x00window"}),
    "NUL in a refund": ("issue_refund", {"order_id": "ORD-1001", "amount_cents": 1, "reason": "a\x00b"}),
    "half a surrogate pair": ("send_reply", {"body": "hi \ud800", "citations": []}),
    "NaN in a list": ("send_reply", {"body": "hi", "citations": [float("nan")]}),
    "NUL in an argument name": ("lookup_order", {"order_id": "ORD-1001", "a\x00": 1}),
    "NUL in the tool name": ("lookup\x00", {}),
    "tool name is a list": (["lookup_order"], {}),
    "tool name is missing": (None, None),
    "very deep nesting": ("send_reply", {"body": "hi", "citations": nested(5000)}),
    "deeper than the limit": ("send_reply", {"body": "hi", "citations": nested(980)}),
    "argument names of two types": ("send_reply", {1: "a", "body": "hi"}),
    "very large number": ("issue_refund", {"order_id": "ORD-1001", "amount_cents": 10**5000, "reason": "r"}),
}


@pytest.mark.parametrize("name, args", BAD.values(), ids=BAD)
def test_a_bad_call_is_refused_and_logged(desk, ana, count, name, args):
    with pytest.raises(Rejected):
        desk.for_agent(ana).call(name, args)
    assert events(desk, ana) == ["rejected"]
    assert count("requests") == 0


def test_a_database_error_in_a_write_check_is_a_refusal(desk, ana, count):
    def check(conn, args, ctx, lock):
        conn.execute("select 1/0")

    desk.register("broken", writes=True, args={}, check=check, apply=lambda *a: {})
    with pytest.raises(Rejected, match="DivisionByZero"):
        desk.for_agent(ana).call("broken", {})
    assert events(desk, ana) == ["check_failed"]
    assert count("requests") == 0


def test_a_bug_in_a_tool_is_a_refusal(desk, ana, count):
    def bug(*a):
        raise KeyError("oops")

    desk.register("buggy_read", writes=False, args={}, run=bug)
    desk.register("buggy_write", writes=True, args={}, check=bug, apply=bug)
    for name in ("buggy_read", "buggy_write"):
        with pytest.raises(Rejected, match="KeyError"):
            desk.for_agent(ana).call(name, {})
    assert events(desk, ana) == ["read_failed", "check_failed"]
    assert count("requests") == 0


def test_a_check_that_returns_something_unstorable_is_a_refusal(desk, ana, count):
    desk.register("odd", writes=True, args={}, check=lambda *a: {"n": Decimal(1)}, apply=lambda *a: {})
    with pytest.raises(Rejected, match="TypeError"):
        desk.for_agent(ana).call("odd", {})
    assert events(desk, ana) == ["check_failed"] and count("requests") == 0


def test_long_arguments_are_cut_in_the_log(desk, ana):
    with pytest.raises(Rejected):
        desk.for_agent(ana).call("send_reply", {"body": "x" * 5000, "citations": []})
    assert len(desk.audit(ana)[0]["detail"]["args"]["truncated"]) == 2000

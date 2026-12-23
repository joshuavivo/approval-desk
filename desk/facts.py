"""What a person should know before signing, read from the tables at that moment.

A request can wait for days. The checks stored with it say what was true when
the agent asked; these say what is true now.
"""

from typing import NamedTuple

WINDOW_DAYS = 30


class Facts(NamedTuple):
    refunded: dict  # order id -> cents refunded so far
    stopped: set    # messages with a refund that did not go through
    days: dict      # refund request id -> days since delivery, today or on the day it was decided
    status: dict    # refund request id -> the order's status


def facts_now(desk):
    with desk.connect(read_only=True) as conn:
        refunded = {r["order_id"]: r["n"] for r in conn.execute(
            "select order_id, sum(amount_cents)::int as n from refunds group by order_id").fetchall()}
        stopped = {r["message_id"] for r in conn.execute(
            "select message_id from requests where status in ('denied', 'failed') and tool <> 'send_reply' "
            "union select message_id from audit_log l where event = 'rejected' and detail->>'tool' = 'issue_refund' "
            "and not exists (select 1 from requests r where r.message_id = l.message_id and r.tool = 'issue_refund')").fetchall()}
        orders = conn.execute(
            "select r.id, o.status, coalesce(r.decided_at::date, current_date) - o.delivered_at as days "
            "from requests r join orders o on o.id = r.args->>'order_id' where r.tool = 'issue_refund'").fetchall()
    return Facts(refunded, stopped, {r["id"]: r["days"] for r in orders}, {r["id"]: r["status"] for r in orders})


def money(cents):
    return f"${cents // 100:,}.{cents % 100:02d}"


def warnings_for(row, facts):
    found = []
    if row["tool"] == "issue_refund":
        days = facts.days.get(row["id"])
        if days is None or days > WINDOW_DAYS:
            when = "The order is not delivered" if days is None else f"Delivered {days} days ago"
            found.append(f"{when}. This is outside the {WINDOW_DAYS}-day refund window.")
        since = facts.refunded.get(row["args"]["order_id"], 0) - row["checks"]["already_refunded_cents"]
        if since:
            found.append(f"{money(since)} was refunded on this order after the agent asked for this.")
    elif row["tool"] == "send_reply" and row["message_id"] in facts.stopped:
        found.append("A refund on this message was denied, failed or turned down by the desk. Check that this reply is still true.")
    return found

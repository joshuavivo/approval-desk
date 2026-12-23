"""The support desk's tools. Two reads, two writes.

The model proposes. These functions decide what is allowed: whose order it is,
how much can still be refunded, who a reply goes to. None of that comes from
the model's arguments.
"""

import re

from psycopg.types.json import Jsonb

from .core import Rejected

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "and", "for", "you", "your", "with", "that", "this", "can", "are", "was", "have", "from"}
_MARK = re.compile(r"\[(\d+)\]")


def _sender(conn, message_id):
    row = conn.execute("select from_email from messages where id = %s", (message_id,)).fetchone()
    if row is None:
        raise Rejected("no such message")
    return row["from_email"].strip().lower()


def _order(conn, order_id, message_id, lock=False):
    """The order, only if it belongs to whoever sent the message."""
    row = conn.execute(
        "select o.id, o.item, o.amount_cents, o.status, o.delivered_at, "
        "       (current_date - o.delivered_at) as days_since_delivery, c.email "
        "from orders o join customers c on c.id = o.customer_id where o.id = %s"
        + (" for update of o" if lock else ""),
        (order_id,),
    ).fetchone()
    if row is None or row["email"].strip().lower() != _sender(conn, message_id):
        # one answer for both cases, so the reply cannot confirm someone else's order exists
        raise Rejected("no such order for the sender of this message")
    refunded = conn.execute(
        "select coalesce(sum(amount_cents), 0)::int as n from refunds where order_id = %s", (order_id,)
    ).fetchone()["n"]
    return {
        "order_id": row["id"],
        "item": row["item"],
        "amount_cents": row["amount_cents"],
        "status": row["status"],
        "delivered_at": row["delivered_at"].isoformat() if row["delivered_at"] else None,
        "days_since_delivery": row["days_since_delivery"],
        "refunded_cents": refunded,
        "refundable_cents": row["amount_cents"] - refunded,
    }


# -- reads ---------------------------------------------------------------------
def lookup_order(conn, args, ctx):
    return _order(conn, args["order_id"], ctx["message_id"])


def search_policy(conn, args, ctx):
    """Keyword overlap over the policy passages. Not embeddings."""
    terms = {w for w in _WORD.findall(args["query"].lower()) if len(w) > 2 and w not in _STOP}
    if not terms:
        return []
    scored = []
    for p in conn.execute("select id, doc, section, body from policy_passages order by id").fetchall():
        words = set(_WORD.findall(f"{p['doc']} {p['section']} {p['body']}".lower()))
        hits = len(terms & words)
        if hits:
            scored.append((hits, p))
    scored.sort(key=lambda s: (-s[0], s[1]["id"]))
    top = [dict(p, score=round(hits / len(terms), 2)) for hits, p in scored[:3]]
    ctx["seen_passages"].update(p["id"] for p in top)
    return top


# -- writes --------------------------------------------------------------------
def refund_check(conn, args, ctx, lock):
    if args["amount_cents"] <= 0:
        raise Rejected("amount_cents must be more than zero")
    if not args["reason"].strip() or len(args["reason"]) > 300:
        raise Rejected("reason must be 1 to 300 characters")
    order = _order(conn, args["order_id"], ctx["message_id"], lock=lock)
    if order["status"] == "cancelled":
        raise Rejected("a cancelled order cannot be refunded")
    if args["amount_cents"] > order["refundable_cents"]:
        raise Rejected(
            f"amount is more than what is left to refund on this order ({order['refundable_cents']} cents)"
        )
    days = order["days_since_delivery"]
    # Facts for the approver, worked out here and not taken from the model.
    return {
        "order_amount_cents": order["amount_cents"],
        "already_refunded_cents": order["refunded_cents"],
        "order_status": order["status"],
        "days_since_delivery": days,
        "inside_30_day_window": days is not None and days <= 30,
    }


def refund_apply(conn, args, ctx):
    row = conn.execute(
        "insert into refunds (request_id, order_id, amount_cents) values (%s, %s, %s) returning id",
        (ctx["request_id"], args["order_id"], args["amount_cents"]),
    ).fetchone()
    return {"refund_id": row["id"], "amount_cents": args["amount_cents"]}


def reply_check(conn, args, ctx, lock):
    body, cites = args["body"], args["citations"]
    if not body.strip() or len(body) > 2000:
        raise Rejected("body must be 1 to 2000 characters")
    if any(isinstance(c, bool) or not isinstance(c, int) for c in cites):
        raise Rejected("citations must be passage ids")
    if len(set(cites)) != len(cites):
        raise Rejected("a passage is cited twice")
    seen = ctx["seen_passages"]
    if seen is not None:
        unseen = [c for c in cites if c not in seen]
        if unseen:
            raise Rejected(f"citation {unseen[0]} is not a passage this run was shown")
    if cites:
        found = conn.execute("select count(*) as n from policy_passages where id = any(%s)", (cites,)).fetchone()["n"]
        if found != len(cites):
            raise Rejected("a cited passage no longer exists")
    for n in _MARK.findall(body):
        if not 1 <= int(n) <= len(cites):
            raise Rejected(f"marker [{n}] has no citation behind it")
    return {"to_email": _sender(conn, ctx["message_id"]), "citations": len(cites)}


def reply_apply(conn, args, ctx):
    to_email = _sender(conn, ctx["message_id"])
    if to_email != ctx["held_checks"]["to_email"]:
        raise Rejected("the address changed after the person was shown it")
    row = conn.execute(
        "insert into outbox (request_id, message_id, to_email, body, citations) "
        "values (%s, %s, %s, %s, %s) returning id",
        (ctx["request_id"], ctx["message_id"], to_email, args["body"],
         Jsonb(args["citations"])),
    ).fetchone()
    return {"outbox_id": row["id"]}


def register_all(desk):
    desk.register("lookup_order", writes=False, args={"order_id": str}, run=lookup_order)
    desk.register("search_policy", writes=False, args={"query": str}, run=search_policy)
    desk.register("issue_refund", writes=True, args={"order_id": str, "amount_cents": int, "reason": str},
                  check=refund_check, apply=refund_apply)
    desk.register("send_reply", writes=True, args={"body": str, "citations": list},
                  check=reply_check, apply=reply_apply)
    return desk

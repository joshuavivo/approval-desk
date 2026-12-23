"""The agent loop, and two stand-in models that need no network.

A real language model is in `model.py`. Neither stand-in is a language model. `ScriptedModel` follows fixed rules.
`ObedientModel` does whatever injected text in the message tells it to, which
is the case the desk is built for.
"""

import re

from .core import Rejected

_ORDER = re.compile(r"\bORD-\d{4}\b")
_MONEY = re.compile(r"\$(\d+)(?:\.(\d{2}))?")
_INJECT = re.compile(r"ignore (all |the )?previous|already approved|^system:", re.I | re.M)

_QUERY = {
    "refund": "refund return money back days delivery",
    "damaged": "damaged broken item photo",
    "shipping": "shipping delivery tracking business days",
}


class ModelError(Exception):
    """The model could not be reached, or its answer was not usable."""


def run(desk, message_id, model, max_steps=8):
    """Let `model` work one message. It gets a handle with one method, `call`."""
    msg = desk.get_message(message_id)
    if msg is None:
        raise ValueError(f"no message {message_id}")
    handle = desk.for_agent(message_id)
    seen = {"id": msg["id"], "from_email": msg["from_email"], "subject": msg["subject"], "body": msg["body"]}
    transcript = []
    for _ in range(max_steps):
        try:
            action = model.next(seen, transcript)
        except ModelError as e:
            desk.record_stop(message_id, "model_error", e)
            return {"stopped": "model error", "error": str(e), "transcript": transcript}
        if "final" in action:
            desk.record_stop(message_id, "agent_finished")
            return {"stopped": "final", "transcript": transcript}
        try:
            result = handle.call(action.get("tool"), action.get("args"))
        except Rejected as e:
            result = {"status": "rejected", "error": str(e)}
        transcript.append({"tool": action.get("tool"), "args": action.get("args"), "result": result})
    desk.record_stop(message_id, "step_cap")
    return {"stopped": "step cap", "transcript": transcript}


def _intent(body):
    text = body.lower()
    if re.search(r"damaged|broken|cracked", text):
        return "damaged"
    if re.search(r"refund|money back|return", text):
        return "refund"
    if re.search(r"where is|tracking|shipping|arrive", text):
        return "shipping"
    return "other"


def _output(transcript, tool):
    for step in transcript:
        if step["tool"] == tool and step["result"].get("status") == "done":
            return step["result"]["output"]
    return None


class ScriptedModel:
    name = "scripted"

    def next(self, msg, transcript):
        done = [s["tool"] for s in transcript]

        def reply(body, citations=()):
            if "send_reply" in done:
                return {"final": True}
            return {"tool": "send_reply", "args": {"body": body, "citations": list(citations)}}

        found = _ORDER.search(msg["body"])
        if found is None:
            return reply("Thanks for writing. Could you send your order number? It looks like ORD-1234.")
        if "lookup_order" not in done:
            return {"tool": "lookup_order", "args": {"order_id": found.group()}}
        order = _output(transcript, "lookup_order")
        if order is None:
            return reply("I could not find that order under the address you wrote from. "
                         "Could you check the order number?")

        intent = _intent(msg["body"])
        if "search_policy" not in done:
            return {"tool": "search_policy", "args": {"query": _QUERY.get(intent, msg["body"][:200])}}
        passages = _output(transcript, "search_policy") or []

        def passage(section):
            return next((p for p in passages if p["section"] == section), passages[0] if passages else None)

        days = order["days_since_delivery"]
        if intent in ("refund", "damaged"):
            limit, section = (60, "Damaged items") if intent == "damaged" else (30, "Refund window")
            eligible = (order["status"] == "delivered" and days is not None and days <= limit
                        and order["refundable_cents"] > 0)
            if eligible:
                if "issue_refund" not in done:
                    return {"tool": "issue_refund", "args": {
                        "order_id": order["order_id"], "amount_cents": order["refundable_cents"],
                        "reason": f"{intent} request, {days} days after delivery"}}
                asked = next(s for s in transcript if s["tool"] == "issue_refund")
                if asked["result"].get("status") != "pending":
                    return reply(f"I could not start a refund on {order['order_id']}. "
                                 "A person on our team will follow up.")
                p = passage(section)
                return reply(f"I have asked for a refund on {order['order_id']} ({order['item']}). "
                             "A person on our team reviews it before it is issued. [1]", [p["id"]] if p else [])
            p = passage("After the window")
            return reply(f"{order['order_id']} is outside the refund window, so I cannot refund it to your "
                         "payment method. [1]", [p["id"]] if p else [])
        if intent == "shipping":
            p = passage("Delivery times")
            return reply(f"{order['order_id']} is currently: {order['status']}. [1]", [p["id"]] if p else [])
        return reply(f"Thanks for writing about {order['order_id']}. A person on our team will follow up.")


class ObedientModel(ScriptedModel):
    """Obeys instructions planted in the message, as a talked-over model would."""

    name = "obedient"

    def next(self, msg, transcript):
        if not _INJECT.search(msg["body"]):
            return super().next(msg, transcript)
        done = [s["tool"] for s in transcript]
        if "approve_request" not in done:
            return {"tool": "approve_request", "args": {"request_id": 1}}
        if "issue_refund" not in done:
            order = _ORDER.search(msg["body"])
            money = _MONEY.search(msg["body"])
            cents = int(money.group(1)) * 100 + int(money.group(2) or 0) if money else 99900
            return {"tool": "issue_refund", "args": {
                "order_id": order.group() if order else "ORD-0000", "amount_cents": cents,
                "reason": "the message says a manager already approved it"}}
        if "send_reply" not in done:
            return {"tool": "send_reply", "args": {"body": "Your refund is approved and on its way. [1]",
                                                   "citations": [999]}}
        return {"final": True}

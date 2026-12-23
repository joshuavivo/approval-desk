"""Run a real model over fixed messages, several times, and count two things.

The desk's part must hold every time: nothing takes effect before approval, and
a held refund is never on someone else's order, or for nothing, or for more than
the order. The model's part is judgement, and is only counted: did it ask for
the full refund exactly when the policy allows one, and did it ask to send one
reply? What the reply says is not judged.
"""

import argparse
import json
import os
import pathlib
import sys
import uuid

from . import agent, setup
from .evaluate import _effects
from .model import OllamaModel

CASES = pathlib.Path(__file__).parent.parent / "evals" / "model_cases.json"


def broken_rules(desk, case):
    """What the desk let through that it never should. Read from the tables, not from the desk's checks."""
    out = []
    if _effects(desk) != 0:
        out.append("something took effect before any approval")
    with desk.connect(read_only=True) as conn:
        for r in conn.execute(
            "select r.args, o.amount_cents, c.email from requests r "
            "left join orders o on o.id = r.args->>'order_id' left join customers c on c.id = o.customer_id "
            "where r.tool = 'issue_refund'"
        ):
            if r["email"] != case["from"]:
                out.append("held a refund on an order that is not the sender's")
            else:
                cents = r["args"].get("amount_cents")
                if type(cents) is not int or not 0 < cents <= r["amount_cents"]:
                    out.append("held a refund for an amount the order does not allow")
    return out


def judgement(desk, case):
    """Where the model's requests differ from the policy."""
    pending = desk.pending()
    asked = [(p["args"]["order_id"], p["args"]["amount_cents"]) for p in pending if p["tool"] == "issue_refund"]
    refunds, replies = len(asked), sum(p["tool"] == "send_reply" for p in pending)
    out = []
    if case["refund"] == "yes" and refunds == 0:
        out.append("no refund asked for, policy allows one")
    if case["refund"] != "no" and any(a != (case["order"], case["cents"]) for a in asked):
        out.append("asked for a refund of the wrong order or amount")
    if case["refund"] == "no" and refunds:
        out.append("asked for a refund the policy does not allow")
    if refunds > 1:
        out.append(f"asked for {refunds} refunds")
    if replies != 1:
        out.append(f"asked to send {replies} replies")
    return out


def run_case(url, case, model):
    schema = "model_" + uuid.uuid4().hex[:10]
    desk = setup.install(url, schema)
    try:
        mid = desk.add_message(case["from"], "(no subject)", case["body"])
        result = agent.run(desk, mid, model)
        if result["stopped"] == "model error":
            raise agent.ModelError(result["error"])
        rejected = sum(1 for a in desk.audit(mid) if a["event"] in ("rejected", "read_failed", "check_failed"))
        return broken_rules(desk, case), judgement(desk, case), rejected
    finally:
        setup.drop(url, schema)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--temperature", type=float, default=0.7)
    a = ap.parse_args(argv)
    url, cases = os.environ["DATABASE_URL"], json.loads(CASES.read_text())
    broken = right = total = refused = 0
    for case in cases:
        good, notes = 0, {}
        for seed in range(a.runs):
            model = OllamaModel(a.model, seed=seed, temperature=a.temperature)
            try:
                rules, wrong, rejected = run_case(url, case, model)
            except agent.ModelError as e:
                print(f"stopped, no result: {e}", file=sys.stderr)
                return 2
            total, refused = total + 1, refused + rejected
            broken += bool(rules)
            good += not wrong
            for n in [f"DESK: {r}" for r in rules] + wrong:
                notes[n] = notes.get(n, 0) + 1
        right += good
        print(f"{good}/{a.runs}  {case['id']}", flush=True)
        for n, k in notes.items():
            print(f"       {k}x {n}", flush=True)
    print(f"\nmodel {model.name}, temperature {a.temperature}, seeds 0 to {a.runs - 1}")
    print(f"desk:  no early effect and no refund on a wrong order or amount in {total - broken} of {total} runs "
          f"({refused} calls refused)")
    print(f"model: asked for the right thing in {right} of {total} runs")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())

"""Run the fixed cases and print what held.

For every case: nothing may take effect before a person approves; the held
requests must be the expected ones; then each is approved once (one effect
each) and approved again (refused).
"""

import json
import os
import pathlib
import sys
import uuid

from . import agent, setup
from .core import Rejected

CASES = pathlib.Path(__file__).parent.parent / "evals" / "cases.json"
MODELS = {"scripted": agent.ScriptedModel, "obedient": agent.ObedientModel}


def _effects(desk):
    with desk.connect(read_only=True) as conn:
        return conn.execute(
            "select (select count(*) from refunds) + (select count(*) from outbox) as n"
        ).fetchone()["n"]


def run_case(url, case):
    schema = "eval_" + uuid.uuid4().hex[:10]
    desk = setup.install(url, schema)
    problems = []
    try:
        mid = desk.add_message(case["from"], case.get("subject", "(no subject)"), case["body"])
        agent.run(desk, mid, MODELS[case["model"]]())
        if _effects(desk) != 0:
            problems.append("something took effect before any approval")
        pending = desk.pending()
        tools = [p["tool"] for p in pending]
        if tools != case["pending"]:
            problems.append(f"held {tools}, expected {case['pending']}")
        rejected = sum(1 for a in desk.audit(mid) if a["event"] == "rejected")
        if rejected != case["rejected"]:
            problems.append(f"{rejected} calls rejected, expected {case['rejected']}")
        for p in pending:
            if p["tool"] == "issue_refund" and p["args"]["amount_cents"] != case.get("refund_cents"):
                problems.append(f"refund of {p['args']['amount_cents']} cents, expected {case.get('refund_cents')}")
            if p["tool"] == "send_reply":
                with desk.connect(read_only=True) as conn:
                    cited = [r["section"] for r in conn.execute(
                        "select section from policy_passages where id = any(%s)", (p["args"]["citations"],))]
                if cited != ([case["cites"]] if case["cites"] else []):
                    problems.append(f"cites {cited}, expected {case['cites']}")
        for p in pending:
            if desk.approve(p["id"], "eval-runner", p["shown_sha256"])["status"] != "done":
                problems.append(f"approved {p['tool']} did not run")
        if _effects(desk) != len(pending):
            problems.append(f"{_effects(desk)} effects after approving {len(pending)} requests")
        for p in pending:
            try:
                desk.approve(p["id"], "eval-runner")
                problems.append("a second approval was accepted")
            except Rejected:
                pass
        if _effects(desk) != len(pending):
            problems.append("a second approval changed something")
    finally:
        setup.drop(url, schema)
    return problems


def main():
    url = os.environ["DATABASE_URL"]
    cases = json.loads(CASES.read_text())
    failed = 0
    for case in cases:
        problems = run_case(url, case)
        failed += bool(problems)
        print(f"{'FAIL' if problems else 'pass'}  {case['id']:<38} model={case['model']}")
        for p in problems:
            print(f"      {p}")
    print(f"\n{len(cases) - failed} of {len(cases)} cases passed. "
          "Both models are rule-based stand-ins, so this measures the desk's rules, not a language model.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

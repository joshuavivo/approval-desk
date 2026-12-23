"""One refund request, end to end, against a real Postgres. No model, no network."""

import os
import uuid

from . import agent, setup
from .core import Rejected


def main():
    url, schema = os.environ["DATABASE_URL"], "demo_" + uuid.uuid4().hex[:8]
    desk = setup.install(url, schema)
    try:
        mid = desk.add_message("ana@example.test", "refund", "Hi, I'd like a refund for ORD-1001 please.")
        print("message from ana@example.test: I'd like a refund for ORD-1001 please.\n\n== the agent works it")
        for step in agent.run(desk, mid, agent.ScriptedModel())["transcript"]:
            r = step["result"]
            print(f"  {step['tool']:<14} {'HELD as request ' + str(r['request_id']) if r['status'] == 'pending' else 'ran (read-only)'}")
        print("\n== what a person is shown")
        pending = desk.pending()
        for p in pending:
            print(f"  request {p['id']}: {p['tool']} {p['args']}\n     server checks: {p['checks']}")
        refund = next(p for p in pending if p["tool"] == "issue_refund")
        reply = next(p for p in pending if p["tool"] == "send_reply")
        print("\n== pat approves the refund, then clicks approve again")
        print("  first click: ", desk.approve(refund["id"], "pat", refund["shown_sha256"]))
        try:
            desk.approve(refund["id"], "pat")
        except Rejected as e:
            print("  second click: refused,", e)
        print("\n== sam denies the reply")
        print(" ", desk.deny(reply["id"], "sam", "I'll write this one myself"))
        with desk.connect(read_only=True) as conn:
            n = conn.execute("select count(*) as n, coalesce(sum(amount_cents),0) as c from refunds").fetchone()
            o = conn.execute("select count(*) as n from outbox").fetchone()["n"]
        print(f"\nrefunds issued: {n['n']} ({n['c']} cents)   replies queued: {o}\n\n== the log")
        for a in desk.audit():
            print(f"  {a['id']:>2} {a['actor']:<6} {a['event']:<16} request={a['request_id'] or '-'}")
    finally:
        setup.drop(url, schema)


if __name__ == "__main__":
    main()

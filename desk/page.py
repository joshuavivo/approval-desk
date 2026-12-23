"""The HTML of the page. No scripts: every button is a form, every link a plain link.

The agent writes slips. A slip waits on the desk until a person signs it or
sends it back, and then it carries their name and a stamp.
"""

import unicodedata
from html import escape
from pathlib import Path

from .facts import facts_now, money, warnings_for

CSS = (Path(__file__).parent / "page.css").read_text()


# Invisible too, but not in a control or format category.
_BLANK = {0x034F, 0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)}


def e(value):
    """Escaped, with invisible and direction-changing characters spelled out."""
    return escape("".join(
        f"[U+{ord(c):04X}]" if unicodedata.category(c) in ("Cf", "Cc", "Cs", "Zl", "Zp")
        and c not in "\n\r\t" or ord(c) in _BLANK else c
        for c in str(value)), quote=True)


# What the log shows for an event. The stored name does not change.
_EVENTS = {"read_ran": "looked up", "requested": "asked, held", "agent_finished": "agent finished"}


def _steps(audit):
    """What the agent did with one message, in order, as (went wrong, words)."""
    for a in audit:
        d, tool = a["detail"], a["detail"].get("tool")
        if a["event"] == "read_ran" and tool == "lookup_order":
            yield False, f"Looked up {d['args']['order_id']}"
        elif a["event"] == "read_ran" and tool == "search_policy":
            yield False, f"Searched the policy for: {d['args']['query']}"
        elif a["event"] == "read_ran":
            yield False, f"Used {tool}"
        elif a["event"] == "requested":
            yield False, {"issue_refund": "Wrote a refund slip", "send_reply": "Wrote a reply"}.get(tool, f"Asked for {tool}")
        elif a["event"] == "rejected":
            name = str(tool)  # the model picks it, so a long one must not push the reason out
            yield True, f"Tried {name if len(name) <= 60 else name[:60] + '…'}. The desk said no: {d['why']}"
        elif a["event"] in ("read_failed", "check_failed"):
            yield True, f"{tool} failed: {d['error']}"
        elif a["event"] == "model_error":
            yield True, f"The model stopped: {d.get('error', '')}"
        elif a["event"] == "step_cap":
            yield True, "Stopped after too many steps"


def _slip(row, token, passages, facts, *, typed, new, lead, problem):
    """One request: to sign while it waits, signed and stamped after that."""
    args, checks, waiting = row["args"], row["checks"], row["status"] == "pending"
    warnings = warnings_for(row, facts) if waiting else []
    warned, amount = "".join(f'<p class="warn">{e(w)}</p>' for w in warnings), ""
    if row["tool"] == "issue_refund":
        title, days = "Refund slip", facts.days.get(row["id"])
        amount = f'<span class="t amount">{money(args["amount_cents"])}</span>'
        status = facts.status.get(row["id"], checks["order_status"]) if waiting else checks["order_status"]
        rows = (("Order", f"{args['order_id']}, {money(checks['order_amount_cents'])}"),
                ("Delivered", f"{days} days ago" if days is not None else f"No, {status}"),
                ("Refunded", f"{money(checks['already_refunded_cents'])} before this"), ("Agent says", args["reason"]))
        body = "<dl>" + "".join(f'<div class="row"><dt>{k}</dt><dd class="t">{e(v)}</dd></div>' for k, v in rows) + "</dl>"
    elif row["tool"] == "send_reply":
        title, body = f"Reply to {checks['to_email']}", f'<p class="t words">{e(args["body"])}</p>'
        cited = [(n, passages[pid]) for n, pid in enumerate(args["citations"], 1) if pid in passages]
        if cited:
            body += (f'<details class="cites"><summary>Policy it cites: {e(", ".join(p["section"] for _, p in cited))}</summary>'
                     + "".join(f'<p>[{n}] {e(p["doc"])}, {e(p["section"])}: {e(p["body"])}</p>' for n, p in cited) + "</details>")
    else:
        title, body = row["tool"], f'<p class="t words">{e(args)}</p>'
    if waiting:
        # A refused form comes back with the cursor in it, so the reason for it is on screen.
        in_note = " autofocus" if problem and typed.get("note", "").strip() else ""
        in_name = " autofocus" if problem and not in_note else ""
        # The reason comes before Approve here and after it on screen: Tab from the name must not land on Approve,
        # where the first space typed would press it.
        end = f"""<form method="post" action="/decide"><button disabled hidden></button>{token}<input type="hidden" name="id" value="{row['id']}">
<input type="hidden" name="at" value="{row['message_id']}"><input type="hidden" name="sha" value="{e(row['shown_sha256'])}">
<input type="hidden" name="warned" value="{e(" ".join(warnings))}">
<label class="sign"><span class="flag">Sign here</span><input class="name" name="who" value="{e(typed.get("who", ""))}" required maxlength="120" autocomplete="off"{in_name}></label>
{f'<p class="warn" role="alert">{e(problem)}</p>' if problem else ""}<div class="deny"><label>Reason, if you deny<input name="note" value="{e(typed.get("note", ""))}" maxlength="300" autocomplete="off"{in_note}></label><button name="do" value="deny">Deny</button></div>
<button{' class="go"' if lead and not warned else ""} name="do" value="approve">{"Approve anyway" if warned else "Approve"}</button></form>"""
    else:
        result, when = row["result"] or {}, row["decided_at"]  # stray SQL can leave these empty
        word, why = {"done": ("Approved", ""), "denied": ("Denied", result.get("note", "")),
                     "failed": ("Failed", result.get("error", ""))}[row["status"]]
        end = (f'<div class="signed"><div><p class="name">{e(row["decided_by"])}</p><p class="soft">{f"{when:%H:%M:%S}" if when else "no time"}{": " if why else ""}{e(why)}</p></div>'
               f'<span class="t stamp{"" if row["status"] == "done" else " no"}{" new" if new else ""}">{word}</span></div>')
    return (f'<section class="paper slip{" refund" if amount else ""}{" lead" if lead else ""}{" check" if warned else ""}"><div class="head"><h2>{e(title)}</h2>{amount}</div>'
            f'{body}{warned}{end}</section>')


def page(desk, token, model_name, at=None, running=(), notice="", refused=None, decided=None):
    """One message and its slips. `refused` is a form that was turned down, so what was typed is still there."""
    with desk.connect(read_only=True) as conn:
        messages = conn.execute("select * from messages order by id").fetchall()
        requests = conn.execute("select * from requests order by id").fetchall()
        passages = {p["id"]: p for p in conn.execute("select * from policy_passages").fetchall()}
    audit, hidden = desk.audit(), f'<input type="hidden" name="token" value="{token}">'
    facts = facts_now(desk)
    waiting = [r["message_id"] for r in requests if r["status"] == "pending"]
    worked = {m["id"] for m in messages if desk.was_worked(m["id"])}
    ids = [m["id"] for m in messages]
    if at not in ids:  # what needs a person first, then what the agent has not read
        at = next((i for i in ids if i in waiting), next((i for i in ids if i not in worked), ids[0] if ids else None))

    nav = ""
    for m in messages:
        n = waiting.count(m["id"])
        state = ("Working" if m["id"] in running else f"{n} to sign" if n else "Done" if m["id"] in worked else "New")
        nav += (f'<a href="/?m={m["id"]}"{" aria-current=page" if m["id"] == at else ""}{" class=done" if state == "Done" else ""}><strong>{e(m["subject"])}</strong>'
                f'<span{" class=due" if n and m["id"] not in running else ""}>{state}</span></a>')

    # Why a form was turned down is said on its slip, next to the buttons, while that slip is still open.
    on_slip = next((r["id"] for r in requests if refused and r["message_id"] == at and r["status"] == "pending" and refused.get("id") == str(r["id"])), None)
    said = "" if on_slip else f'<p class="said{"" if refused is None else " no"}" role="status">{e(notice)}</p>' if notice else ""
    desk_top, busy = "", at in running
    for m in messages:
        if m["id"] != at:
            continue
        steps = list(_steps(a for a in audit if a["message_id"] == at))
        items = "".join(f'<li{" class=no" if bad else ""}>{e(words if len(words) <= 200 else words[:200] + "…")}</li>' for bad, words in steps)
        # Open while it works and when something went wrong; otherwise one line, out of the way.
        did = (f'<details class="did"{" open" if busy or any(bad for bad, _ in steps) else ""}><summary>What the agent did, {len(steps)} {"step" if len(steps) == 1 else "steps"}</summary>'
               f'<ol>{items}{"<li class=now>Working</li>" if busy else ""}</ol></details>') if steps or busy else ""
        lead = next((r["id"] for r in requests if r["message_id"] == at and r["status"] == "pending"), None)
        slips = "" if busy else "".join(
            _slip(r, hidden, passages, facts, typed=refused if r["id"] == on_slip else {}, new=r["id"] == decided,
                  lead=r["id"] == lead, problem=notice if r["id"] == on_slip else "")
            for r in requests if r["message_id"] == at)
        if busy:
            tray = "<h2>The agent is working</h2><p>Anything that needs a signature shows up here when it is done.</p>"
        elif at in worked:
            tray = "<h2>Nothing to sign</h2><p>There are no slips on this message.</p>"
        else:
            tray = (f'<h2>No slips yet</h2><p>The agent reads the message, can look up the order and the refund policy, and writes a slip for anything that needs you.</p>'
                    f'<form class="blank" method="post" action="/work">{hidden}<input type="hidden" name="id" value="{at}">'
                    f"<button class=\"go\">Run the agent</button>{'<p class=soft>A local model can take 10 seconds or more.</p>' if model_name.startswith('ollama') else ''}</form>")
        right = f'<div class="slips">{slips}</div>' if slips else f'<div class="tray">{tray}</div>'
        desk_top = (f'<div class="open"><div>{said}<section class="paper letter"><p class="soft">Message {at} from {e(m["from_email"])}</p><h2>{e(m["subject"])}</h2>'
                    f'<p class="t">{e(m["body"])}</p></section>{did}</div>{right}</div>')
    log = "".join(
        f'<tr><td>{a["at"]:%H:%M:%S}</td><td>{e(a["actor"])}</td><td>{e(_EVENTS.get(a["event"], a["event"].replace("_", " ")))}</td>'
        f'<td>{e(a["detail"].get("tool", ""))}</td><td>{a["message_id"] or ""}</td><td>{a["request_id"] or ""}</td>'
        f'<td>{e(a["detail"].get("why") or a["detail"].get("error") or a["detail"].get("note") or "")}</td></tr>'
        for a in reversed(audit))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">{'<meta http-equiv="refresh" content="2">' if busy else ''}
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Approval desk</title><style>{CSS}</style></head>
<body><header><h1>Approval desk</h1><p>The agent writes the slips. Nothing goes out until a person signs.</p></header>
<main><nav aria-label="Messages">{nav}</nav>{desk_top or said}</main>
<footer><details><summary><span class="count">Log, {len(audit)} {"entry" if len(audit) == 1 else "entries"}</span><span class="shut">Close the log</span></summary><div class="log paper" tabindex="0" role="region" aria-label="Log"><p class="soft">Newest first. The database refuses edits and deletes.</p><table><tr><th>Time</th><th>Who</th><th>What</th><th>Tool</th><th>Message</th><th>Request</th><th>Why</th></tr>{log}</table></div></details>
<p class="soft">Made-up shop: no money moves and no email is sent. Agent: {e(model_name)}.</p></footer>
</body></html>"""

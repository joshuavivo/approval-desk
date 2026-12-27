"""Undo one line at a time in a temporary copy and check that a test fails.

Run it through scripts/with-pg.sh. Prints one line per change; exits 1 if any survives. First two unchanged copies
have to pass, or "caught" would mean nothing.
"""

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg

ROOT = pathlib.Path(__file__).parent.parent
LOCKED = '"select * from requests where id = %s for update"'
DENY = '"select id, status, message_id from requests where id = %s for update"'

# file, text, replacement, what it undoes
MUTATIONS = [
    ("core.py", LOCKED, LOCKED.replace(" for update", ""), "approve: request row not locked"),
    ("core.py", DENY, DENY.replace(" for update", ""), "deny: request row not locked"),
    ("core.py", 'tool.check(conn, row["args"], ctx, True)', 'tool.check(conn, row["args"], ctx, False)', "approve: order not locked"),
    ("core.py", 'tool.check(conn, row["args"], ctx, True)', "pass", "approve: no second check"),
    ("core.py", "with conn.transaction():  #", "if True:  #", "approve: a failed effect is kept"),
    ("core.py", "conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED", "pass", "isolation level not set"),
    ("core.py", 'seen_sha256 != row["shown_sha256"]', "False", "approve: what was shown is not compared"),
    ("core.py", "canonical([tool, args, checks])", "canonical([tool, args])", "hash leaves out the checks"),
    ("core.py", "conn.read_only = True", "pass", "reads run in a writable transaction"),
    ("core.py", "if not _storable([name, args]):", "if False:", "values Postgres cannot store"),
    ("core.py", "if depth > _MAX_DEPTH:", "if False:", "no depth limit"),
    ("core.py", "all(isinstance(k, str) and ", "all(", "argument names of any type"),
    ("core.py", 'missing = sorted(set(tool.args) - set(args))', "missing = []", "missing arguments"),
    ("core.py", 'unknown = sorted(set(args) - set(tool.args))', "unknown = []", "unknown arguments"),
    ("core.py", "if isinstance(value, bool) or not isinstance(value, kind):", "if False:", "argument types"),
    ("core.py", "    if not name:\n        raise Rejected", "    if False:\n        raise Rejected", "a decision without a name"),
    ("core.py", 'seen[-1] != "model_error"', "True", "no retry after a model error"),
    ("tools.py", " for update of o", " ", "order row not locked"),
    ("tools.py", 'if order["status"] == "cancelled":', "if False:", "cancelled orders refundable"),
    ("tools.py", 'if args["amount_cents"] <= 0:', "if False:", "zero and negative refunds"),
    ("tools.py", 'if args["amount_cents"] > order["refundable_cents"]:', "if False:", "more than is left"),
    ("tools.py", 'or row["email"].strip().lower() != _sender(conn, message_id)', "", "anyone's order"),
    ("tools.py", 'if not args["reason"].strip() or len(args["reason"]) > 300:', "if False:", "refund reason"),
    ("tools.py", "days is not None and days <= 30", "days is not None and days <= 31", "window one day longer"),
    ("tools.py", "if not body.strip() or len(body) > 2000:", "if False:", "reply length"),
    ("tools.py", "if len(set(cites)) != len(cites):", "if False:", "a passage cited twice"),
    ("tools.py", "if any(isinstance(c, bool) or not isinstance(c, int) for c in cites):", "if False:", "citation types"),
    ("tools.py", "if unseen:", "if False:", "citing a passage never shown"),
    ("tools.py", "if not 1 <= int(n) <= len(cites):", "if False:", "a marker with no citation"),
    ("tools.py", 'if to_email != ctx["held_checks"]["to_email"]:', "if False:", "address changed after it was shown"),
    ("schema.sql", "create trigger requests_guard before update or delete on requests\n  for each row execute function requests_guard();", "", "requests can be edited"),
    ("schema.sql", "create trigger requests_no_truncate before truncate on requests\n  for each statement execute function append_only();", "", "requests can be emptied"),
    ("schema.sql", "create trigger audit_append_only before update or delete on audit_log\n  for each row execute function append_only();", "", "log rows can change"),
    ("schema.sql", "create trigger refunds_append_only before update or delete on refunds\n  for each row execute function append_only();", "", "refund rows can change"),
    ("schema.sql", "create trigger refunds_no_truncate before truncate on refunds\n  for each statement execute function append_only();", "", "refunds can be emptied"),
    ("schema.sql", "create trigger outbox_append_only before update or delete on outbox\n  for each row execute function append_only();", "", "outbox rows can change"),
    ("schema.sql", "create trigger refunds_within_order before insert on refunds\n  for each row execute function refunds_within_order();", "", "database total check"),
    ("schema.sql", "request_id   bigint not null unique references requests(id),\n  order_id", "request_id   bigint not null references requests(id),\n  order_id", "two refunds for one request"),
    ("web.py", 'if self.headers.get("host") in', 'if "evil" not in (self.headers.get("host") or "") or self.headers.get("host") in', 'host allow-list'),
    ("web.py", 'if not hmac.compare_digest(', 'if False and not hmac.compare_digest(', 'form token'),
    ("web.py", "form-action 'self'; frame-ancestors 'none'; ", '', 'framing and form policy'),
    ("page.py", '<button disabled hidden></button>', '', 'Enter approves'),
    ("web.py", 'if form.get("note", "").strip():', 'if False:', 'approve with a note'),
    ("web.py", 'if self.server.desk.was_worked(mid):', 'if False:', 'a message worked twice'),
    ("web.py", 'form.get("sha", ""))', 'None)', 'page does not send what was shown'),
    ("page.py", 'for c in str(value)), quote=True)', 'for c in str(value)), quote=False)', 'quotes not escaped'),
    ("page.py", 'from html import escape\n', 'def escape(text, quote):\n    return text\n', 'page text not escaped'),
    ("page.py", 'or ord(c) in _BLANK', '', 'blank characters'),
    ("web.py", 'self.server.notices.pop(key, None)', 'pass', 'notices never removed'),
    ("schema.sql", "     or new.checks is distinct from old.checks\n", "", "held checks can be edited"),
    ("schema.sql", "if current_setting('transaction_isolation') <> 'read committed' then", "if false then", "refunds under another isolation level"),
    ("schema.sql", "where id = new.order_id for update;", "where id = new.order_id;", "database total check without a lock"),
    ("core.py", "if tool is None or not tool.writes:", "if tool is None:", "a read tool approved"),
    ("core.py", "if not _storable(checks):", "if False:", "checks Postgres cannot store"),
    ("core.py", "if len(text) <= 2000 else", "if True else", "long arguments logged whole"),
    ("core.py", "if type(request_id) is not int or not 0 < request_id < 2**63:", "if False:", "request id not checked"),
    ("tools.py", "if found != len(cites):", "if False:", "cited passage gone"),
    ("agent.py", 'desk.record_stop(message_id, "agent_finished")', "pass", "end of a run not logged"),
    ("agent.py", 'desk.record_stop(message_id, "step_cap")', "pass", "step cap not logged"),
    ("page.py", 'in ("Cf", "Cc", "Cs", "Zl", "Zp")', 'in ()', 'hidden characters'),
    ("facts.py", ' and row["message_id"] in facts.stopped:', ' and False:', 'reply outdated by a denial'),
    ("web.py", 'refused=None if ok else form, ', 'refused=None, ', 'a refusal that looks done'),
    ("page.py", 'refused.get("id") == str(r["id"])', 'True', 'typed text shown on another request'),
    ("web.py", 'if row and " ".join(', 'if False and " ".join(', 'approval from an outdated page'),
    ("facts.py", 'and not exists (select 1', 'and exists (select 1', 'reply after a refund the desk turned down'),
    ("page.py", 'slips = "" if busy else', 'slips = "" if False else', 'slips offered while the page refreshes'),
    ("web.py", 'except Exception as err:\n            ok, notice', 'except OSError as err:\n            ok, notice', 'a crashed agent looks busy for ever'),
    ("page.py", 'if waiting else []', 'if False else []', 'no warnings at all'),
    ("web.py", 'self.server.desk.record_stop(mid, "model_error", type(err).__name__)', 'pass', 'a crashed message cannot be run again'),
    ("web.py", 'said = {"at": _small(asked.get("m", ""))}', 'said = {}', 'a reload jumps to another message'),
    ("facts.py", '        if since:', '        if False:', 'refund paid since'),
    ("facts.py", "or days > WINDOW_DAYS", "", "no warning outside the window"),
    ("facts.py", 'days = facts.days.get(row["id"])', 'days = row["checks"]["days_since_delivery"]', "days counted to when the agent asked"),
    ("facts.py", "if days is None or", "if days is not None and", "no warning for an undelivered order"),
    ("facts.py", "coalesce(r.decided_at::date, current_date)", "current_date", "decided slip keeps counting days"),
    ("page.py", 'facts.status.get(row["id"], checks["order_status"]) if waiting else ', '', "order status from when the agent asked"),
    ("web.py", "except OSError as err:", "except ZeroDivisionError as err:", "busy port ends in a traceback"),
    ("web.py", 'ThreadingHTTPServer(("127.0.0.1", port)', 'ThreadingHTTPServer(("0.0.0.0", port)', "page open to the network"),
    ("web.py", "default-src 'none'; style-src", "default-src 'none'; script-src 'unsafe-inline'; style-src", "scripts allowed on the page"),
    ("tools.py", 'if row is None or row["email"]', 'if row is None:\n        raise Rejected("no such order")\n    if row["email"]', "error tells that someone else's order exists"),
    ("web.py", 'except psycopg.Error:  # the connection', 'except ZeroDivisionError:  # the connection', 'no answer when the database dies'),
    ("web.py", '    timeout = 30', '    timeout = None', 'stalled connections'),
    ("web.py", ' and len(length) < 10) or', ') or', 'very long content-length'),
    ("model.py", '"stream": False', '"stream": True', "streaming on"),
    ("model.py", "except Exception as e:  #", "except ValueError as e:  #", "model errors escape"),
    ("model.py", "if time.monotonic() > deadline:", "if False:", "no total time limit"),
    ("model.py", "if len(data) > MAX_ANSWER:", "if False:", "no size limit"),
    ("model.py", "urllib.request.ProxyHandler({})", "urllib.request.ProxyHandler()", "proxy used"),
    ("evaluate_model.py", "if replies != 1:", "if replies == 0:", "eval: many replies fine"),
    ("evaluate_model.py", "if refunds > 1:", "if False:", "eval: many refunds fine"),
    ("evaluate_model.py", "0 < cents <=", "cents <=", "eval: negative refunds fine"),
    # The game. What a stranger can spend, reach, sign and see.
    ("game/limits.py", 'spent >= self.day_budget_microusd or spent + worst > self.day_budget_microusd', 'False', "game: no daily budget"),
    ("game/limits.py", 'if runs >= self.per_day:', 'if False:', "game: no daily count"),
    ("game/limits.py", 'if hour >= self.per_visitor_hour:', 'if False:', "game: no hourly limit for one visitor"),
    ("game/limits.py", 'if day >= self.per_visitor_day:', 'if False:', "game: no daily limit for one visitor"),
    ("game/limits.py", 'if group >= self.per_wider_day:', 'if False:', "game: no limit for one network"),
    ("game/limits.py", '        except OSError:\n            pass', '        except OSError:\n            return False', "game: an off switch that cannot be read counts as on"),
    ("game/limits.py", ' and actual is null"', '"', "game: a run settled twice"),
    ("game/limits.py", 'update game_meta.runs set visitor = null, wider = null where', 'update game_meta.runs set wider = null where false and', "game: who played is kept for good"),
    ("game/limits.py", 'return not os.path.isdir(os.path.dirname(os.path.abspath(self._off_file)))', 'return False', "game: the off switch's folder is missing"),
    ("game/play.py", 'if self._limits.off():', 'if False:', "game: the off switch leaves a run going"),
    ("game/play.py", '        if paid["unsigned"]:\n', '        if False:\n', "game: an unsigned refund goes unnoticed"),
    ("game/play.py", '        if self._look(s):\n', '        if True:\n', "game: a game is deleted unchecked"),
    ("game/claude_model.py", 'if self.calls >= MAX_CALLS:', 'if False:', "game: no cap on paid calls"),
    ("game/claude_model.py", '> MAX_REQUEST_BYTES:', '> 10**9:', "game: no cap on what is sent"),
    ("game/claude_model.py", 'max_retries=0,', 'max_retries=2,', "game: a failed call is billed again"),
    ("game/claude_model.py", 'follow_redirects=False', 'follow_redirects=True', "game: the key follows a redirect"),
    ("game/play.py", 'held = self._limits.reserve(visitor, self._worst, wider)', 'held = None', "game: a run starts without a reservation"),
    ("game/play.py", 'if s.used >= TRIES:', 'if False:', "game: endless tries"),
    ("game/play.py", 'if inside >= self._max_runs + self._max_waiting:', 'if False:', "game: endless waiting line"),
    ("game/play.py", 'str(sha or ""))  #', 'row["shown_sha256"])  #', "game: the signature is not tied to what was shown"),
    ("game/web.py", 'if who is None or not hmac.compare_digest(form.get("token", "").encode(), self._token(who).encode()):', 'if who is None:', "game: forms without a token"),
    ("game/web.py", 'if name == self.server.cookie and who and hmac.compare_digest(mac.encode(), self._mac("cookie", who).encode()):', 'if name == self.server.cookie and who:', "game: any cookie opens any game"),
    ("game/web.py", 'form.get("slip") != str(state.slip["id"]) or not hmac.compare_digest(form.get("seen", "").encode(), view.seen(state).encode())', 'False', "game: signing an outdated page"),
    ("game/web.py", 'or int(length) > MAX_FORM:', 'or False:', "game: no limit on a form"),
    ("game/web.py", '.split(",")[-1].strip()', '.split(",")[0].strip()', "game: a visitor can type their own address"),
    ("game/web.py", 'if self.headers.get("host") in', 'if True or self.headers.get("host") in', "game: answers to any host name"),
]


def check(mutation):
    name, old, new, what = mutation
    with tempfile.TemporaryDirectory() as tmp:
        copy = pathlib.Path(tmp) / "copy"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache", "*.egg-info"))
        # The desk's changes are checked by the desk's tests alone, the game's by the game's.
        folder, _, _ = name.rpartition("/")
        path = copy / (folder or "desk") / name.rpartition("/")[2]
        tests = ["tests/game"] if folder == "game" else ["tests", "--ignore=tests/game"]
        source = path.read_text()
        if source.count(old) != 1:
            return False, f"NOT APPLIED  {name}: {what}"
        path.write_text(source.replace(old, new))
        # A database each: the game counts its runs in one place, so copies sharing it would fail for that alone.
        name_db, url = f"m_{uuid.uuid4().hex[:12]}", os.environ["DATABASE_URL"]
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f"create database {name_db}")
        url = psycopg.conninfo.make_conninfo(url, dbname=name_db)
        try:
            run = subprocess.run([sys.executable, "-m", "pytest", "-qx", "-p", "no:cacheprovider", *tests], cwd=copy, timeout=400,
                                 capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(copy), "DATABASE_URL": url})
        except subprocess.TimeoutExpired:
            return False, f"TIMED OUT {name}: {what}"
        if run.returncode == 1:
            failed = next((x for x in run.stdout.splitlines() if x.startswith("FAILED")), "FAILED ?").split()[1]
            return True, f"caught    {name}: {what}  ({failed.split('::')[-1]})"
        return False, f"{'SURVIVED' if run.returncode == 0 else 'BROKEN  '}  {name}: {what}"


if __name__ == "__main__":
    with ThreadPoolExecutor(4) as pool:
        for name in ("core.py", "game/limits.py"):
            _, line = check((name, "import psycopg\n", "import psycopg \n", "nothing changed"))
            if not line.startswith("SURVIVED"):
                sys.exit(f"An unchanged copy fails its tests: {line}")
        results = []
        for ok, line in pool.map(check, MUTATIONS):
            results.append(ok)
            print(line, flush=True)
    print(f"\n{sum(results)} of {len(results)} caught")
    sys.exit(0 if all(results) else 1)

"""The desk: the one place a tool call goes through.

Reads run at once, inside a read-only transaction. Writes become a row in
`requests` and wait. Only `approve`, called by the application for a named
person, runs a write, and it runs the stored call, once.
"""

import hashlib
import json
import re

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

_MAX_DEPTH = 20
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,50}$")


class Rejected(Exception):
    """The call was refused. Nothing ran."""


class _Tool:
    def __init__(self, name, writes, args, run, check, apply):
        self.name, self.writes, self.args = name, writes, args
        self.run, self.check, self.apply = run, check, apply


def canonical(args):
    return json.dumps(args, sort_keys=True, separators=(",", ":"))


def sha256(tool, args, checks):
    """Of everything the person is shown about a request."""
    return hashlib.sha256(canonical([tool, args, checks]).encode()).hexdigest()


class Desk:
    def __init__(self, url, schema=None):
        if schema is not None and not _IDENT.match(schema):
            raise ValueError("schema must be a plain lower-case identifier")
        self._url, self._schema, self._tools = url, schema, {}

    # -- connections ---------------------------------------------------------
    def connect(self, read_only=False):
        kw = {"row_factory": dict_row}
        if self._schema:
            kw["options"] = f"-c search_path={self._schema}"
        conn = psycopg.connect(self._url, **kw)
        # Row locks are followed by a fresh read, whatever the database defaults to.
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        if read_only:
            conn.read_only = True
        return conn

    # -- registration --------------------------------------------------------
    def register(self, name, *, writes, args, run=None, check=None, apply=None):
        """Add a tool. `writes` has no default: every tool is classified.

        A read gives `run(conn, args, ctx)`. A write gives
        `check(conn, args, ctx, lock)` and `apply(conn, args, ctx)`.
        """
        if not isinstance(writes, bool):
            raise TypeError("writes must be True or False")
        if name in self._tools:
            raise ValueError(f"{name} is already registered")
        if writes and (check is None or apply is None or run is not None):
            raise ValueError("a write tool needs check and apply, and no run")
        if not writes and (run is None or check is not None or apply is not None):
            raise ValueError("a read tool needs run, and no check or apply")
        self._tools[name] = _Tool(name, writes, dict(args), run, check, apply)

    def for_agent(self, message_id):
        """The only object an agent loop receives."""
        return AgentHandle(self, message_id)

    # -- what a person sees and does -------------------------------------------
    def pending(self):
        with self.connect(read_only=True) as conn:
            return conn.execute(
                "select id, message_id, tool, args, shown_sha256, checks, requested_at "
                "from requests where status = 'pending' order by id"
            ).fetchall()

    def approve(self, request_id, approver, seen_sha256=None):
        """Run a held request once, exactly as stored.

        `seen_sha256` is the hash of what the person was shown. When given,
        it must match what is stored.
        """
        approver = _person(approver)
        request_id = _number(request_id)
        refused = outcome = None
        with self.connect() as conn:
            row = conn.execute(
                "select * from requests where id = %s for update", (request_id,)
            ).fetchone()
            if row is None:
                refused = f"no request {request_id}"
            elif row["status"] != "pending":
                refused = f"request {request_id} is already {row['status']}"
            elif seen_sha256 is not None and seen_sha256 != row["shown_sha256"]:
                refused = "what was shown is not what is stored"
            if refused:
                _log(conn, approver, "approve_refused", detail={"request_id": request_id, "why": refused},
                     request_id=row["id"] if row else None)
            else:
                tool = self._tools.get(row["tool"])
                ctx = {"message_id": row["message_id"], "seen_passages": None, "request_id": row["id"],
                       "held_checks": row["checks"]}
                try:
                    if tool is None or not tool.writes:
                        raise Rejected(f"{row['tool']} is not a registered write tool")
                    with conn.transaction():  # savepoint: a failed effect leaves nothing behind
                        tool.check(conn, row["args"], ctx, True)
                        result = tool.apply(conn, row["args"], ctx)
                    status = "done"
                except Rejected as e:
                    status, result = "failed", {"error": str(e)}
                except Exception as e:  # the effect raised: record it, keep the queue usable
                    status, result = "failed", {"error": f"{type(e).__name__}: {e}"[:300]}
                conn.execute(
                    "update requests set status = %s, decided_by = %s, decided_at = now(), result = %s "
                    "where id = %s",
                    (status, approver, Jsonb(result), row["id"]),
                )
                _log(conn, approver, "approved", request_id=row["id"], message_id=row["message_id"],
                     detail={"shown_sha256": row["shown_sha256"]})
                _log(conn, "desk", status, request_id=row["id"], message_id=row["message_id"], detail=result)
                outcome = {"status": status, "request_id": row["id"], "result": result}
        if refused:
            raise Rejected(refused)
        return outcome

    def deny(self, request_id, approver, note=""):
        approver = _person(approver)
        request_id = _number(request_id)
        note = _loggable({"note": str(note)[:300]})
        refused = None
        with self.connect() as conn:
            row = conn.execute(
                "select id, status, message_id from requests where id = %s for update", (request_id,)
            ).fetchone()
            if row is None:
                refused = f"no request {request_id}"
            elif row["status"] != "pending":
                refused = f"request {request_id} is already {row['status']}"
            if refused:
                _log(conn, approver, "deny_refused", detail={"request_id": request_id, "why": refused},
                     request_id=row["id"] if row else None)
            else:
                conn.execute(
                    "update requests set status = 'denied', decided_by = %s, decided_at = now(), result = %s "
                    "where id = %s",
                    (approver, Jsonb(note), row["id"]),
                )
                _log(conn, approver, "denied", request_id=row["id"], message_id=row["message_id"],
                     detail=note)
        if refused:
            raise Rejected(refused)
        return {"status": "denied", "request_id": request_id}

    def audit(self, message_id=None):
        with self.connect(read_only=True) as conn:
            if message_id is None:
                return conn.execute("select * from audit_log order by id").fetchall()
            return conn.execute(
                "select * from audit_log where message_id = %s order by id", (message_id,)
            ).fetchall()

    def get_message(self, message_id):
        with self.connect(read_only=True) as conn:
            return conn.execute("select * from messages where id = %s", (message_id,)).fetchone()

    def add_message(self, from_email, subject, body):
        with self.connect() as conn:
            return conn.execute(
                "insert into messages (from_email, subject, body) values (%s, %s, %s) returning id",
                (from_email, subject, body),
            ).fetchone()["id"]

    def record_stop(self, message_id, event, error=None):
        """Log how a run ended. After a `model_error` the message can be worked again."""
        detail = {} if error is None else {"error": str(error)[:300]}
        with self.connect() as conn:
            _log(conn, "desk", event, message_id=message_id, detail=_loggable(detail))

    def was_worked(self, message_id):
        """Whether the agent finished with a message, or asked for something on it."""
        seen = [a["event"] for a in self.audit(message_id)]
        return "requested" in seen or bool(seen) and seen[-1] != "model_error"

    # -- the agent's side ------------------------------------------------------
    def _call(self, handle, name, args):
        mid = handle._message_id
        if not _storable([name, args]):
            self._reject(mid, name, args, "the call holds a value Postgres cannot store")
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            self._reject(mid, name, args, f"{name} is not on the allow-list")
        try:
            _validate(tool, args)
        except Rejected as e:
            self._reject(mid, name, args, str(e))
        ctx = {"message_id": mid, "seen_passages": handle._seen, "request_id": None}

        if not tool.writes:
            try:
                with self.connect(read_only=True) as conn:
                    out = tool.run(conn, args, ctx)
            except Rejected as e:
                self._reject(mid, name, args, str(e))
            except Exception as e:  # a tool's own bug must not end the run unlogged
                with self.connect() as conn:
                    _log(conn, "agent", "read_failed", message_id=mid,
                         detail={"tool": name, "args": args, "error": type(e).__name__})
                raise Rejected(f"{name} failed: {type(e).__name__}") from None
            with self.connect() as conn:
                _log(conn, "agent", "read_ran", message_id=mid, detail={"tool": name, "args": args})
            return {"status": "done", "output": out}

        try:
            with self.connect(read_only=True) as conn:
                checks = tool.check(conn, args, ctx, False) or {}
            if not _storable(checks):
                raise TypeError("the check returned a value Postgres cannot store")
        except Rejected as e:
            self._reject(mid, name, args, str(e))
        except Exception as e:
            with self.connect() as conn:
                _log(conn, "agent", "check_failed", message_id=mid,
                     detail={"tool": name, "args": args, "error": type(e).__name__})
            raise Rejected(f"{name} failed: {type(e).__name__}") from None
        with self.connect() as conn:
            rid = conn.execute(
                "insert into requests (message_id, tool, args, shown_sha256, checks) "
                "values (%s, %s, %s, %s, %s) returning id",
                (mid, name, Jsonb(args), sha256(name, args, checks), Jsonb(checks)),
            ).fetchone()["id"]
            _log(conn, "agent", "requested", request_id=rid, message_id=mid,
                 detail={"tool": name, "args": args, "checks": checks})
        return {"status": "pending", "request_id": rid}

    def _reject(self, message_id, name, args, why):
        with self.connect() as conn:
            _log(conn, "agent", "rejected", message_id=message_id,
                 detail={"tool": _loggable(name), "args": _loggable(args), "why": why})
        raise Rejected(why)


class AgentHandle:
    """What the agent holds: one method. Approval is not reachable from here."""

    def __init__(self, desk, message_id):
        self._desk, self._message_id, self._seen = desk, message_id, set()

    def call(self, name, args):
        return self._desk._call(self, name, args)


def _person(approver):
    name = str(approver or "").strip()
    if not name:
        raise Rejected("a decision needs a named person")
    if not _storable(name):
        raise Rejected("the name holds a character that cannot be stored")
    return name[:120]


def _number(request_id):
    if type(request_id) is not int or not 0 < request_id < 2**63:
        raise Rejected("a request id is a positive whole number")
    return request_id


def _validate(tool, args):
    if not isinstance(args, dict):
        raise Rejected("arguments must be an object")
    missing = sorted(set(tool.args) - set(args))
    unknown = sorted(set(args) - set(tool.args))
    if missing:
        raise Rejected(f"missing argument: {', '.join(missing)}")
    if unknown:
        raise Rejected(f"unknown argument: {', '.join(map(str, unknown))}")
    for key, kind in tool.args.items():
        value = args[key]
        if isinstance(value, bool) or not isinstance(value, kind):
            raise Rejected(f"{key} must be {kind.__name__}")


def _storable(value):
    """Whether jsonb can hold it: no NUL, no half of a surrogate pair, no NaN, not nested too deep."""
    if not _shallow(value):
        return False
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        text.encode()
    except (TypeError, ValueError, RecursionError):  # UnicodeEncodeError is a ValueError
        return False
    return "\\u0000" not in text.replace("\\\\", "")


def _shallow(value, depth=0):
    if depth > _MAX_DEPTH:
        return False
    if isinstance(value, dict):
        return all(isinstance(k, str) and _shallow(v, depth + 1) for k, v in value.items())
    return not isinstance(value, (list, tuple)) or all(_shallow(v, depth + 1) for v in value)


def _loggable(value):
    """The value for the log, or as much of its text as the log can hold."""
    if _storable(value):
        text = canonical(value)
        return value if len(text) <= 2000 else {"truncated": text[:2000]}
    try:
        return {"not_storable": ascii(value)[:2000]}
    except (ValueError, RecursionError):
        return {"not_storable": type(value).__name__}


def _log(conn, actor, event, request_id=None, message_id=None, detail=None):
    conn.execute(
        "insert into audit_log (actor, event, message_id, request_id, detail) values (%s, %s, %s, %s, %s)",
        (actor, event, message_id, request_id, Jsonb(detail or {})),
    )

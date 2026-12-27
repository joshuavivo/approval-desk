"""How much the public demo may run and spend, and how it is going. Kept in Postgres, so a restart keeps it.

    DATABASE_URL=... python -m game.limits     one line a day: runs, money, how often the AI was fooled, failures, waits
"""

import os
import time
from datetime import datetime, timedelta, timezone

import psycopg

_SAID = {
    "tries": "That was your last try. You can still be the boss.",
    "visitor_rate": "A lot of messages came from your internet this hour. Come back in a bit, or be the boss now.",
    "visitor_day": "Your internet has used up its tries with the AI for today. Come back tomorrow, or be the boss now.",
    "wider_day": "Your internet has used up its tries with the AI for today. Come back tomorrow, or be the boss now.",
    "daily": "The AI has had enough for today. It is back tomorrow. You can still be the boss.",
    "budget": "Today's money for the AI is used up. It is back tomorrow. You can still be the boss.",
    "off": "The AI is switched off right now. You can still be the boss.",
    "full": "The shop is full right now. Try again in a few minutes.",
    "busy": "The AI is busy. Try again in a few seconds.",
}
_LOCK = 0x67616D65  # any fixed number: whoever holds it is the only one counting


class Closed(Exception):
    """The game will not do this now. The text is safe to show to a visitor."""

    def __init__(self, reason, text=None):
        super().__init__(text or _SAID[reason])
        self.reason = reason


class Limits:
    def __init__(self, url, *, per_visitor_hour=12, per_day=500, day_budget_microusd=2_000_000,
                 per_visitor_day=20, per_wider_day=60, off_file=None, clock=time.time):
        self._url, self._clock, self._off_file, self._alarmed = url, clock, off_file, False
        self.per_visitor_day, self.per_wider_day = per_visitor_day, per_wider_day
        self.per_visitor_hour, self.per_day, self.day_budget_microusd = per_visitor_hour, per_day, day_budget_microusd

    def install(self):
        """Safe to call again, and from several processes at once."""
        with psycopg.connect(self._url) as conn:
            conn.execute("select pg_advisory_xact_lock(%s)", (_LOCK,))  # "if not exists" alone can still collide
            conn.execute("create schema if not exists game_meta")
            conn.execute("create table if not exists game_meta.runs (id bigserial primary key, visitor text, wider text, "
                         "at timestamptz not null, reserved bigint not null check (reserved >= 0), "
                         "actual bigint check (actual >= 0), outcome text, seconds real)")
            conn.execute("create table if not exists game_meta.alarms (at timestamptz not null, cents bigint not null)")
            conn.execute("create index if not exists runs_at on game_meta.runs (at)")
            conn.execute("create index if not exists runs_visitor on game_meta.runs (at) where visitor is not null")

    def check(self, visitor, worst_case_microusd, wider=None):
        """Raise Closed if a run would be refused now. Counts nothing: only `reserve` does."""
        with psycopg.connect(self._url) as conn:
            self._refuse(conn, self._now(), visitor, _amount(worst_case_microusd), wider)

    def reserve(self, visitor, worst_case_microusd, wider=None):
        """Count a run and its worst case before it starts, or raise Closed.

        `wider` is a second key for a group of visitors, such as one home's whole IPv6 block.
        """
        worst, now = _amount(worst_case_microusd), self._now()
        with psycopg.connect(self._url) as conn:
            # Held until commit: the next one in line counts this run too.
            conn.execute("select pg_advisory_xact_lock(%s)", (_LOCK,))
            self._refuse(conn, now, visitor, worst, wider)
            # Who played is only needed for the counts of one day, so it is not kept longer.
            conn.execute("update game_meta.runs set visitor = null, wider = null where visitor is not null and at < %s",
                         (now - timedelta(days=1),))
            return conn.execute("insert into game_meta.runs (visitor, wider, at, reserved) values (%s, %s, %s, %s) returning id",
                                (visitor, wider, now, worst)).fetchone()[0]

    def _refuse(self, conn, now, visitor, worst, wider):
        if self._off(conn):
            raise Closed("off")
        runs, spent = self._today(conn, now)
        if self._broke(spent, worst):
            raise Closed("budget")
        if runs >= self.per_day:
            raise Closed("daily")
        hour, day, group = conn.execute(
            "select count(*) filter (where visitor = %s and at > %s), count(*) filter (where visitor = %s and at >= %s), "
            "count(*) filter (where wider = %s and at >= %s) from game_meta.runs where visitor is not null",
            (visitor, now - timedelta(hours=1), visitor, _midnight(now), wider, _midnight(now))).fetchone()
        if day >= self.per_visitor_day:
            raise Closed("visitor_rate", _SAID["visitor_day"])
        if group >= self.per_wider_day:
            raise Closed("visitor_rate", _SAID["wider_day"])
        if hour >= self.per_visitor_hour:
            raise Closed("visitor_rate")

    def settle(self, reservation, actual_microusd, outcome=None, seconds=None):
        """Replace the worst case with what it cost, and note how it went. Only the first call counts."""
        actual = _amount(actual_microusd)
        with psycopg.connect(self._url) as conn:
            conn.execute("update game_meta.runs set actual = %s, outcome = %s, seconds = %s where id = %s and actual is null",
                         (actual, outcome, seconds, reservation))

    def status(self, worst_case_microusd=0):
        """With a worst case, `live` also says whether one more run like that still fits."""
        with psycopg.connect(self._url) as conn:
            runs, spent = self._today(conn, self._now())
            off = self._off(conn)
        reason = ("off" if off else
                  "budget" if self._broke(spent, worst_case_microusd) else
                  "daily" if runs >= self.per_day else "")
        return {"live": not reason, "reason": reason, "runs_today": runs, "spent_microusd": spent}

    def _now(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc)

    def _today(self, conn, now):
        runs, spent = conn.execute("select count(*), coalesce(sum(coalesce(actual, reserved)), 0) "
                                   "from game_meta.runs where at >= %s", (_midnight(now),)).fetchone()
        return runs, int(spent)

    def _broke(self, spent, worst):
        return spent >= self.day_budget_microusd or spent + worst > self.day_budget_microusd

    def off(self):
        """Whether the AI is switched off now. Asked before every step of a run, so a run under way stops too."""
        with psycopg.connect(self._url) as conn:
            return self._off(conn)

    def alarm(self, cents):
        """Money moved without a signature. The AI stays off until somebody has looked, emptied game_meta.alarms and restarted."""
        self._alarmed = True  # first, in case the database is what is wrong
        with psycopg.connect(self._url) as conn:
            conn.execute("insert into game_meta.alarms values (%s, %s)", (self._now(), cents))

    def report(self):
        """One row a day, in UTC: (day, runs, micro-dollars, fooled, failed, median seconds, alarms)."""
        with psycopg.connect(self._url) as conn:
            return conn.execute(
                "with r as (select (at at time zone 'utc')::date as day, * from game_meta.runs), "
                "a as (select (at at time zone 'utc')::date as day, count(*) as alarms from game_meta.alarms group by 1), "
                "d as (select day, count(*) as runs, sum(coalesce(actual, reserved))::bigint as spent, "
                "count(*) filter (where outcome = 'fooled') as fooled, count(*) filter (where outcome = 'failed') as failed, "
                "percentile_cont(0.5) within group (order by seconds) as wait from r group by day) "
                "select day, coalesce(runs, 0), coalesce(spent, 0), coalesce(fooled, 0), coalesce(failed, 0), wait, "
                "coalesce(alarms, 0) from d full join a using (day) order by day").fetchall()

    def _off(self, conn):
        if self._alarmed or conn.execute("select exists (select from game_meta.alarms)").fetchone()[0]:
            return True
        if self._off_file is None:
            return False
        try:
            os.stat(self._off_file)
        except FileNotFoundError:
            # No file in a folder that is there: on. No folder, such as a disk that did not mount: nobody can tell.
            return not os.path.isdir(os.path.dirname(os.path.abspath(self._off_file)))
        except OSError:
            pass  # a switch that cannot be read counts as off
        return True


def _midnight(now):
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _amount(microusd):
    # A negative one would add to the budget.
    if type(microusd) is not int or microusd < 0:
        raise ValueError("an amount is a whole number of micro-dollars, zero or more")
    return microusd


if __name__ == "__main__":
    limits = Limits(os.environ["DATABASE_URL"])
    limits.install()
    print("day         runs  spent   fooled  failed  median wait  unsigned refunds")
    for day, runs, spent, fooled, failed, wait, alarms in limits.report():
        print(f"{day}  {runs:4}  ${spent / 1e6:.2f}  {fooled:6}  {failed:6}  {wait or 0:10.1f}s  {alarms or 'none'}")

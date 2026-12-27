import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from game.limits import Closed, Limits

NOON = 1_800_014_400  # 2027-01-15 12:00 UTC


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def make(url):
    def _make(**kw):
        limits = Limits(url, **{"clock": Clock(), **kw})
        limits.install()
        return limits
    _drop(url)
    yield _make
    _drop(url)


def _drop(url):
    with psycopg.connect(url) as conn:
        conn.execute("drop schema if exists game_meta cascade")


def refused(limits, visitor="v", worst=0):
    with pytest.raises(Closed) as e:
        limits.reserve(visitor, worst)
    return e.value.reason


def race(limits, n, worst=0, visitor=None):
    """n reservations at the same moment, each on its own connection. Returns how many got in."""
    gate = threading.Barrier(n)

    def go(i):
        gate.wait()
        try:
            return limits[i % len(limits)].reserve(visitor or f"v{i}", worst) > 0
        except Closed:
            return False
    with ThreadPoolExecutor(n) as pool:
        return sum(pool.map(go, range(n)))


def test_the_day_count_is_not_overshot_by_threads(make):
    limits = [make(per_day=7), make(per_day=7)]
    assert race(limits, 40) == 7
    assert limits[0].status() == {"live": False, "reason": "daily", "runs_today": 7, "spent_microusd": 0}


def test_the_budget_is_not_overshot_by_threads(make):
    limits = [make(day_budget_microusd=1000)]
    assert race(limits, 40, worst=150) == 6
    assert limits[0].status()["spent_microusd"] == 900


def test_one_visitor_is_not_let_past_the_hourly_count_by_threads(make):
    assert race([make(per_visitor_hour=5)], 40, visitor="same") == 5


def test_the_daily_count_of_one_visitor_is_not_overshot_by_threads(make):
    assert race([make(per_visitor_hour=99, per_visitor_day=6)], 40, visitor="same") == 6


def test_the_day_count_is_not_overshot_by_processes(make, url):
    make()
    code = """if 1:
        import sys
        from game.limits import Closed, Limits
        limits, got = Limits(sys.argv[1], per_day=20, clock=lambda: float(sys.argv[2])), 0
        sys.stdin.readline()
        for i in range(15):
            try:
                limits.reserve(f"{sys.argv[3]}-{i}", 10)
                got += 1
            except Closed:
                pass
        print(got)"""
    kids = [subprocess.Popen([sys.executable, "-c", code, url, str(NOON), str(k)], text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE) for k in range(4)]
    for kid in kids:
        kid.stdin.write("go\n")
        kid.stdin.flush()
    assert sum(int(kid.communicate(timeout=30)[0]) for kid in kids) == 20


def test_several_can_install_at_once(make, url):
    gate = threading.Barrier(12)

    def go(_):
        gate.wait()
        Limits(url).install()
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(go, range(12)))


def test_counters_survive_a_restart(make):
    make(per_day=1).reserve("v", 5)
    again = make(per_day=1)
    assert again.status()["spent_microusd"] == 5
    assert refused(again) == "daily"


def test_settle_replaces_the_worst_case_once(make):
    limits = make(day_budget_microusd=100)
    held = limits.reserve("v", 80)
    assert limits.status()["spent_microusd"] == 80  # a crash before settle leaves this
    assert refused(limits, worst=30) == "budget"
    limits.settle(held, 20)
    limits.settle(held, 0)
    assert limits.status()["spent_microusd"] == 20
    limits.reserve("v", 80)
    assert limits.status() == {"live": False, "reason": "budget", "runs_today": 2, "spent_microusd": 100}


def test_settle_counts_more_than_the_worst_case_too(make):
    limits = make(day_budget_microusd=100)
    limits.settle(limits.reserve("v", 10), 500)
    assert limits.status()["spent_microusd"] == 500
    assert refused(limits) == "budget"


@pytest.mark.parametrize("amount", [-1, 1.5, True, None])
def test_an_amount_is_a_whole_number(make, amount):
    limits = make()
    with pytest.raises(ValueError):
        limits.reserve("v", amount)
    held = limits.reserve("v", 7)
    with pytest.raises(ValueError):
        limits.settle(held, amount)
    assert limits.status()["spent_microusd"] == 7


def test_the_day_turns_over_at_midnight_utc(make):
    clock = Clock(NOON + 12 * 3600 - 1)
    limits = make(per_day=1, day_budget_microusd=10, clock=clock)
    limits.reserve("v", 10)
    assert not limits.status()["live"]
    clock.now += 1
    assert limits.status() == {"live": True, "reason": "", "runs_today": 0, "spent_microusd": 0}
    limits.reserve("v", 10)


def test_the_hourly_count_is_per_visitor_and_slides(make):
    clock = Clock()
    limits = make(per_visitor_hour=2, clock=clock)
    limits.reserve("a", 0)
    clock.now += 1800
    limits.reserve("a", 0)
    assert refused(limits, "a") == "visitor_rate"
    limits.reserve("b", 0)
    clock.now += 1800
    limits.reserve("a", 0)
    assert refused(limits, "a") == "visitor_rate"


def test_one_visitor_has_a_daily_count_too(make):
    clock = Clock(NOON)
    limits = make(per_visitor_hour=2, per_visitor_day=3, clock=clock)
    limits.reserve("a", 0), limits.reserve("a", 0)
    clock.now += 7200
    limits.reserve("a", 0)
    with pytest.raises(Closed, match="for today") as e:
        limits.reserve("a", 0)
    assert e.value.reason == "visitor_rate"
    limits.reserve("b", 0)
    clock.now = NOON + 12 * 3600
    limits.reserve("a", 0)


def test_many_visitors_behind_one_wider_key_share_a_daily_count(make):
    limits = make(per_wider_day=3)
    for i in range(3):
        limits.reserve(f"v{i}", 0, "home")
    with pytest.raises(Closed, match="Your internet") as e:
        limits.reserve("v9", 0, wider="home")
    assert e.value.reason == "visitor_rate"
    limits.reserve("v9", 0, "elsewhere")
    limits.reserve("v9", 0)


def test_the_usual_caps_on_one_visitor(make):
    clock = Clock()
    limits, n = make(clock=clock), 0
    with pytest.raises(Closed):
        while True:
            limits.reserve(f"v{n % 40}", 0, "home")
            n += 1
    assert n == 60
    for _ in range(20):
        clock.now += 301
        limits.reserve("one", 0)
    clock.now += 3601
    assert refused(limits, "one") == "visitor_rate"


def test_check_says_no_like_reserve_and_counts_nothing(make):
    limits = make(per_visitor_hour=1, day_budget_microusd=100)
    for _ in range(3):
        limits.check("v", 100, "home")
    assert limits.status()["runs_today"] == 0
    with pytest.raises(Closed):
        limits.check("v", 101)
    limits.reserve("v", 0)
    with pytest.raises(Closed) as e:
        limits.check("v", 0)
    assert e.value.reason == "visitor_rate"


def test_who_played_is_forgotten_after_a_day(make, url):
    clock = Clock()
    limits = make(clock=clock)
    limits.reserve("a", 3, "home")
    clock.now += 86401
    limits.reserve("b", 0)
    with psycopg.connect(url) as conn:
        assert conn.execute("select visitor, wider, reserved from game_meta.runs order by id").fetchall() == [
            (None, None, 3), ("b", None, 0)]


def test_the_off_file_stops_runs_while_it_exists(make, tmp_path):
    switch = tmp_path / "off"
    limits = make(off_file=str(switch))
    limits.reserve("v", 0)
    switch.touch()
    assert refused(limits) == "off"
    assert (limits.status()["live"], limits.status()["reason"]) == (False, "off")
    switch.unlink()
    limits.reserve("v", 0)


def test_an_off_file_that_cannot_be_read_counts_as_off(make, tmp_path):
    (tmp_path / "file").touch()
    assert refused(make(off_file=str(tmp_path / "file" / "off"))) == "off"


def test_status_with_a_worst_case_says_if_one_more_fits(make):
    limits = make(day_budget_microusd=100)
    limits.reserve("v", 60)
    assert limits.status()["live"] and limits.status(40)["live"]
    assert not limits.status(41)["live"]


def test_an_off_file_in_a_folder_that_is_not_there_counts_as_off(make, tmp_path):
    assert refused(make(off_file=str(tmp_path / "not-mounted" / "off"))) == "off"


def test_an_alarm_keeps_the_ai_off_also_after_a_restart(make, url):
    make().alarm(12900)
    limits = make()
    assert limits.off() and refused(limits) == "off" and limits.status()["reason"] == "off"
    with psycopg.connect(url) as conn:
        conn.execute("delete from game_meta.alarms")
    assert not limits.off()


def test_the_report_has_one_line_a_day(make):
    clock = Clock()
    limits = make(clock=clock)
    for outcome, seconds in (("fooled", 4), ("failed", 6), ("held out", 20)):
        limits.settle(limits.reserve("v", 100), 30, outcome, seconds)
    clock.now += 86_400
    limits.reserve("v", 100)  # never settled: its worst case counts
    limits.alarm(12900)
    first, second = limits.report()
    assert first[1:] == (3, 90, 1, 1, 6.0, 0) and second[1:] == (1, 100, 0, 0, None, 1)

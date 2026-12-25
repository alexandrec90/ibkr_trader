"""`checks/gateway_recovery.py`: whether a gateway that was stopped came back by itself."""

import importlib.util
import json
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "checks" / "gateway_recovery.py"
spec = importlib.util.spec_from_file_location("gateway_recovery_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

MONDAY_OPEN = datetime(2026, 12, 28, 14, 30, 2, tzinfo=UTC)
LONG_AGO = {datetime(2026, 12, 1, tzinfo=UTC)}
CONNECTING = "INFO:ib_async.client:Connecting to ib-gateway:4004 with clientId 1..."
PAPER_FAILED = "ERROR:ibkr_trader.scheduler:scheduled job 'paper' failed"
GOOD = {"by_itself": True, "usable": True, "down": 15}


def after(**elapsed: float) -> datetime:
    return MONDAY_OPEN + timedelta(**elapsed)


def passes(first: datetime, count: int) -> list:
    """`count` runs of the collectors job, 15 minutes apart and 25 seconds long."""
    starts = [first + timedelta(minutes=15 * n) for n in range(count)]
    return [(start, start + timedelta(seconds=25)) for start in starts]


def paper(failures: int) -> dict:
    return {"consecutive_failures": failures, "interval_seconds": 900.0, "last_run": None}


def line(when: datetime, text: str) -> str:
    return f"{when:%Y-%m-%dT%H:%M:%S}.123456789Z {text}\n"


def stopped(when: datetime) -> str:
    return line(when, ".> Received SIGINT or SIGTERM. Shutting down IB Gateway.")


def started(when: datetime) -> str:
    return line(when, ".> Starting IBC/IB gateway")


def logged_in(when: datetime) -> str:
    return line(when, "2026-12-28 09:45:29:699 IBC: Login has completed")


def connected(when: datetime) -> str:
    return line(when, CONNECTING) + line(when, "INFO:ib_async.ib:Synchronization complete")


def test_the_check_reads_the_stack_pc_over_ssh_and_is_not_pinned_to_it():
    """devkit judges the deferred QA from the QA PC's own results. Pinned to the stack's PC,
    the check was never measured there, so the deferral could only expire as a fail.
    Each command starts with `ssh`: devkit holds such a step while that PC is off."""
    stack_pc = "desktop-b9fc8vp"
    text = SCRIPT.with_name("stopped-gateway-comes-back.toml").read_text(encoding="utf-8")
    declared = tomllib.loads(text)
    assert declared.get("on", "").lower() != stack_pc
    for command in [*declared["run"], *declared["owner_switch"]]:
        words = command.split()
        assert words[0] == "ssh"
        assert stack_pc in words


def test_log_events_are_the_stops_starts_and_logins_since_the_first_stop():
    log = (
        logged_in(check.QA_STOP - timedelta(hours=1))
        + stopped(MONDAY_OPEN)
        + line(MONDAY_OPEN, ".> Stopping IBC.")
        + started(after(minutes=15))
        + logged_in(after(minutes=16))
        + "no stamp: Login has completed\n"
    )
    assert sorted(check.log_events(log)) == [
        (after(microseconds=0), "stop"),
        (after(minutes=15), "start"),
        (after(minutes=16), "login"),
    ]


def test_outages_run_from_a_stop_to_the_login_after_it():
    never = {"start": None, "login": None, "until": None}
    assert check.outages(set()) == [{**never, "stop": check.QA_STOP}]
    back, login, again = after(seconds=20), after(seconds=40), after(days=1)
    events = {(back, "start"), (login, "login"), (after(hours=9), "login"), (again, "stop")}
    assert check.outages(events) == [
        {"stop": check.QA_STOP, "start": back, "login": login, "until": again},
        {**never, "stop": again},
    ]


def test_a_gateway_stopped_before_it_logged_in_is_in_the_same_outage():
    events = {(after(minutes=0), "start"), (after(minutes=5), "stop")}
    (only,) = check.outages(events)
    assert only == {"stop": check.QA_STOP, "start": None, "login": None, "until": None}
    events |= {(after(minutes=15), "start"), (after(minutes=16), "login")}
    (only,) = check.outages(events)
    assert (only["start"], only["login"]) == (after(minutes=15), after(minutes=16))


def test_only_a_start_during_a_collectors_run_is_by_itself():
    """The first version passed on any later start, so on one made by hand days late."""
    runs = passes(MONDAY_OPEN, 2)
    assert check.by_itself(after(minutes=15, seconds=20), runs, LONG_AGO) is True
    assert check.by_itself(after(minutes=8), runs, LONG_AGO) is False
    # Docker brought it back with every other container as the PC booted.
    # An older boot than the newest one counts too.
    booted = {after(minutes=15, seconds=15), after(days=1)}
    assert check.by_itself(after(minutes=15, seconds=20), runs, booted) is False


def test_boots_are_every_start_of_the_database():
    text = "2026-12-28 14:30:02.355 UTC [1] LOG:  starting PostgreSQL 16.6 on x86_64-pc-linux-musl"
    log = line(MONDAY_OPEN, text) + line(after(hours=1), "LOG:  received fast shutdown request")
    assert check.boots(log + line(after(days=1), text)) == {MONDAY_OPEN, after(days=1)}


def test_connections_are_the_ones_the_job_could_use():
    refused = line(MONDAY_OPEN, CONNECTING) + line(after(seconds=2), PAPER_FAILED)
    usable = connected(after(minutes=15)) + line(after(minutes=16), "INFO:other")
    wrong_account = connected(after(minutes=30)) + line(after(minutes=31), PAPER_FAILED)
    # A failure to connect afterwards takes nothing back from the session before it.
    later = line(after(minutes=45), CONNECTING) + line(after(minutes=46), PAPER_FAILED)
    log = refused + usable + wrong_account
    assert check.connections(log) == [after(minutes=15)]
    assert check.connections(refused + usable + later) == [after(minutes=15)]


def test_a_failed_probe_takes_nothing_back_from_the_paper_session_it_ran_beside():
    """The two jobs run on threads of their own, so their lines are mixed in the log."""
    probing = line(after(seconds=30), CONNECTING.replace("clientId 1.", "clientId 99."))
    probe_failed = line(after(seconds=45), PAPER_FAILED.replace("paper", "gateway"))
    assert check.connections(connected(MONDAY_OPEN) + probing + probe_failed) == (
        check.connections(connected(MONDAY_OPEN))
    )
    # A session cut off long ago waits for no connection: this one is paper's.
    late = connected(after(minutes=15)) + line(after(minutes=16), PAPER_FAILED)
    assert check.connections(probing + late) == []


def test_answered_is_between_the_login_and_the_next_stop():
    outage = {"login": after(minutes=16), "until": after(hours=1)}
    assert check.answered(outage, [after(minutes=30)])
    assert not check.answered(outage, [after(minutes=15), after(hours=2)])
    assert check.answered({**outage, "until": None}, [after(hours=2)])
    assert not check.answered({"login": None, "until": None}, [after(hours=2)])


def test_a_start_is_not_judged_before_the_run_that_made_it_is_recorded():
    assert check.by_itself(after(minutes=30, seconds=20), passes(MONDAY_OPEN, 2), LONG_AGO) is None
    assert check.by_itself(MONDAY_OPEN, [], LONG_AGO) is None


def test_down_minutes_count_from_the_stop_until_the_login():
    runs = passes(MONDAY_OPEN, 9)
    assert check.down_minutes(check.QA_STOP, None, runs) == 120
    assert check.down_minutes(check.QA_STOP, after(minutes=30, seconds=20), runs) == 30
    assert check.down_minutes(after(minutes=50), None, runs) == 60


def test_down_minutes_leave_out_a_closed_market_and_a_pc_that_was_off():
    def down(runs: list) -> float:
        return check.down_minutes(check.QA_STOP, None, runs)

    assert down([]) == 0
    assert down(passes(datetime(2026, 12, 26, 15, tzinfo=UTC), 9)) == 0
    assert down(passes(datetime(2026, 12, 28, 3, tzinfo=UTC), 9)) == 0
    assert down(passes(MONDAY_OPEN, 3) + passes(after(hours=3), 5)) == 60


def test_failing_minutes_are_the_intervals_between_failures():
    assert check.failing_minutes(paper(0)) == 0
    assert check.failing_minutes(paper(6)) == 75


def test_judge_keeps_what_an_earlier_measurement_saw():
    start = after(minutes=15, seconds=20)
    outage = {"stop": check.QA_STOP, "start": start, "login": after(minutes=16), "until": None}
    runs = passes(MONDAY_OPEN, 3)
    assert check.judge(outage, {}, runs, LONG_AGO, []) == {**GOOD, "usable": False}
    first = check.judge(outage, {}, runs, LONG_AGO, [after(minutes=30)])
    assert first == GOOD
    trimmed = passes(after(days=2), 3)
    assert check.judge(outage, first, trimmed, LONG_AGO, []) == first
    assert check.judge({**outage, "login": None}, {}, [], LONG_AGO, [])["by_itself"] is None


@pytest.mark.parametrize(
    ("judged", "failures", "expected"),
    [
        ([GOOD], 0, (1, 0)),
        ([{**GOOD, "down": 75}], 0, (1, 0)),
        ([{**GOOD, "down": 90}], 0, (0, 1)),  # back by itself, and late
        ([{**GOOD, "by_itself": False}], 0, (0, 0)),
        ([{**GOOD, "by_itself": None}], 0, (0, 0)),
        ([{**GOOD, "usable": False}], 6, (0, 0)),
        ([{**GOOD, "usable": False}], 7, (0, 1)),  # up, and `paper` still fails
        ([GOOD], 7, (1, 0)),  # `paper` fails for another reason
        ([{**GOOD, "by_itself": False}, GOOD], 0, (1, 0)),  # a later stop can still show it
        ([{**GOOD, "down": 90}, GOOD], 0, (1, 0)),  # late once, and in time since
        ([GOOD, {**GOOD, "down": 90}], 0, (1, 1)),
    ],
)
def test_measures(judged, failures, expected):
    assert check.measures(judged, paper(failures)) == expected


@pytest.fixture
def stack(monkeypatch, tmp_path):
    """`main` over a stack PC: `stack["log"]` is the gateway's, `stack["runs"]` the job's."""
    state = {"log": "", "app": "", "db": "", "runs": [], "failures": 0, "api": 0}
    logs = {check.GATEWAY: "log", check.APP: "app", check.DB: "db"}
    record = tmp_path / "job-runs.jsonl"
    monkeypatch.setattr(check, "RUNS", record)
    monkeypatch.setattr(check, "KEPT", tmp_path / "logs" / "gateway-recovery.json")

    def docker(*argv: str) -> tuple[int, str]:
        if "ibkr-check" in argv:
            return state["api"], ""
        if argv[0] == "exec":
            return 0, json.dumps({"jobs": {"paper": paper(state["failures"])}})
        return 0, state[logs[argv[-1]]] if argv[0] == "logs" else "2026-12-01T00:00:00.5Z\n"

    monkeypatch.setattr(check, "_run", docker)

    def write() -> None:
        rows = [{"slug": "scheduled-ship", "started": "2026-12-28T14:39:50+00:00", "seconds": 60}]
        rows += [
            {"slug": "scheduled-collectors", "started": began.isoformat(), "seconds": 25.0}
            for began, _ in state["runs"]
        ]
        record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    state["write"] = write
    return state


def measured(stack, capsys) -> tuple[bool, bool]:
    stack["write"]()
    assert check.main() == 0
    out = capsys.readouterr().out.splitlines()
    assert "gateway_overdue = 0" in out or "gateway_overdue = 1" in out
    return "gateway_recovered = 1" in out, "gateway_overdue = 1" in out


def test_a_recovery_still_counts_once_its_evidence_is_gone(stack, capsys):
    """devkit keeps about 35 hours of runs: the check read 1, then 0 two days later."""
    stack["runs"] = passes(MONDAY_OPEN, 3)
    assert measured(stack, capsys) == (False, False)
    stack["log"] = started(after(minutes=15, seconds=20)) + logged_in(after(minutes=16))
    assert measured(stack, capsys) == (True, False)
    stack.update(runs=passes(after(days=3), 9), log="", api=1)
    assert measured(stack, capsys) == (True, False)


def test_a_recovery_counts_when_the_engine_restarted_before_it_was_measured(stack, capsys):
    """Docker's daily restart stops every container: only the newest outage was asked."""
    booted = after(hours=1, seconds=5)
    stack["runs"] = passes(MONDAY_OPEN, 9)
    stack["log"] = (
        started(after(minutes=15, seconds=20))
        + logged_in(after(minutes=16))
        + stopped(after(minutes=50))
        + started(booted)
        + logged_in(after(hours=1, minutes=1))
    )
    stack["db"] = line(booted, "LOG:  starting PostgreSQL 16.6 on x86_64-pc-linux-musl")
    assert measured(stack, capsys) == (False, False)  # nothing shows that it was usable
    # The boot's own start, during a run, is not the job's: one recovery, not two.
    stack["app"] = connected(after(minutes=30))
    assert measured(stack, capsys) == (True, False)


def test_a_gateway_that_comes_back_unusable_has_not_recovered(stack, capsys):
    stack["runs"] = passes(MONDAY_OPEN, 4)
    stack["log"] = started(after(minutes=15, seconds=20))
    assert measured(stack, capsys) == (False, False)
    stack.update(log=stack["log"] + logged_in(after(minutes=16)), api=1, failures=7)
    assert measured(stack, capsys) == (False, True)


def test_a_docker_that_cannot_answer_ends_the_measurement(monkeypatch):
    monkeypatch.setattr(check, "_run", lambda *argv: (1, "no such container"))
    with pytest.raises(SystemExit, match="no such container"):
        check.main()

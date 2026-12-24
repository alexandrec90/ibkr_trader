"""`checks/gateway_recovery.py`: whether the gateway QA stopped came back by itself."""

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


def passes(first: datetime, count: int) -> list:
    """`count` runs of the collectors job, 15 minutes apart and 25 seconds long."""
    starts = [first + timedelta(minutes=15 * n) for n in range(count)]
    return [(start, start + timedelta(seconds=25)) for start in starts]


def paper(failures: int) -> dict:
    return {"consecutive_failures": failures, "interval_seconds": 900.0, "last_run": None}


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


def test_it_came_back_at_the_first_line_logged_after_the_shutdown():
    shutdown = "2026-12-24T19:10:09.123456789Z stopping\n"
    assert check.came_back("") is None
    assert check.came_back(shutdown) is None
    log = f"{shutdown}2026-12-28T14:45:20.5Z later\n2026-12-28T14:45:19.5Z starting\nno stamp\n"
    assert check.came_back(log) == datetime(2026, 12, 28, 14, 45, 19, tzinfo=UTC)


def test_only_a_start_during_a_collectors_run_is_by_itself():
    """The first version passed on any later start, so on one made by hand days late."""
    runs = passes(MONDAY_OPEN, 2)
    assert check.by_itself(MONDAY_OPEN + timedelta(minutes=15, seconds=20), runs)
    assert not check.by_itself(MONDAY_OPEN + timedelta(minutes=8), runs)
    assert not check.by_itself(None, runs)
    assert not check.by_itself(MONDAY_OPEN, [])


def test_down_minutes_count_until_it_came_back():
    runs = passes(MONDAY_OPEN, 9)
    assert check.down_minutes(None, runs) == 120
    assert check.down_minutes(MONDAY_OPEN + timedelta(minutes=30, seconds=20), runs) == 30


def test_down_minutes_leave_out_a_closed_market_and_a_pc_that_was_off():
    assert check.down_minutes(None, []) == 0
    assert check.down_minutes(None, passes(datetime(2026, 12, 26, 15, tzinfo=UTC), 9)) == 0
    assert check.down_minutes(None, passes(datetime(2026, 12, 28, 3, tzinfo=UTC), 9)) == 0
    after_boot = passes(MONDAY_OPEN + timedelta(hours=3), 5)
    assert check.down_minutes(None, passes(MONDAY_OPEN, 3) + after_boot) == 60


def test_overdue_is_past_the_limit_even_once_it_is_back():
    runs = passes(MONDAY_OPEN, 9)
    in_time = MONDAY_OPEN + timedelta(minutes=75, seconds=20)
    late = MONDAY_OPEN + timedelta(minutes=90, seconds=20)
    assert not check.overdue(in_time, runs, paper(0))
    assert check.overdue(late, runs, paper(0))
    assert check.overdue(None, runs, paper(0))


def test_overdue_while_down_also_counts_the_paper_jobs_failures():
    assert check.failing_minutes(paper(0)) == 0
    assert not check.overdue(None, [], paper(6))  # five intervals: 75 minutes, not past them
    assert check.overdue(None, [], paper(7))
    assert not check.overdue(MONDAY_OPEN, [], paper(7))


@pytest.mark.parametrize(
    ("log", "failures", "expected"),
    [
        ("2026-12-28T14:45:19.5Z starting", 0, (1, 0)),
        ("2026-12-28T14:40:00.5Z starting", 0, (0, 0)),
        ("", 1, (0, 0)),
        ("", 7, (0, 1)),
    ],
)
def test_main_prints_the_measures(monkeypatch, capsys, tmp_path, log, failures, expected):
    rows = [
        {"slug": "scheduled-collectors", "started": "2026-12-24T19:00:02+00:00", "seconds": 25.0},
        {"slug": "scheduled-ship", "started": "2026-12-28T14:39:50+00:00", "seconds": 60.0},
        {"slug": "scheduled-collectors", "started": "2026-12-28T14:45:02+00:00", "seconds": 25.7},
    ]
    record = tmp_path / "job-runs.jsonl"
    record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    monkeypatch.setattr(check, "RUNS", record)
    answers = {"logs": log, "exec": json.dumps({"jobs": {"paper": paper(failures)}})}
    monkeypatch.setattr(check, "_docker", lambda *argv: answers[argv[0]])
    assert check.main() == 0
    out = capsys.readouterr().out
    assert "collectors job: 1 runs since the stop\n" in out
    assert f"gateway_recovered = {expected[0]}\n" in out
    assert f"gateway_overdue = {expected[1]}\n" in out

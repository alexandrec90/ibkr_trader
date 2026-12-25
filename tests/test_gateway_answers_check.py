"""`checks/gateway_answers.py`: whether `gateway_recovery.py` reads `app`'s log rightly."""

import importlib
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
CONNECTING = "INFO:ib_async.client:Connecting to ib-gateway:4004 with clientId 1..."
COMPLETED = "INFO:ib_async.ib:Synchronization complete"
CLOSED = (
    "INFO:ib_async.ib:Disconnecting from ib-gateway:4004, 117 B sent in 8 messages, "
    "19.0 kB received in 370 messages, session time 15.2 s."
)
FAILED = "ERROR:ibkr_trader.scheduler:scheduled job 'paper' failed"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("gateway_answers")


def log(*sessions: tuple[str, ...]) -> str:
    """One session every 15 minutes from the open, its lines a second apart."""
    return "".join(
        f"2026-12-28T{15 + n // 4}:{n % 4 * 15:02}:{second:02}.123456789Z {text}\n"
        for n, lines in enumerate(sessions)
        for second, text in enumerate(lines)
    )


def test_a_session_that_closed_after_data_is_answered_and_a_failed_one_is_not(check):
    text = log(
        (CONNECTING, FAILED),
        (CONNECTING, COMPLETED, CLOSED),
        (CONNECTING, COMPLETED, CLOSED, FAILED),
    )
    assert [answered for _, answered, _ in check.judged(text)] == [False, True, False]
    assert check.measures(text) == {
        "answered_sessions": 1,
        "answered_missed": 0,
        "unanswered_counted": 0,
    }


def test_a_connection_line_worded_another_way_is_missed(check):
    text = log((CONNECTING, "INFO:ib_async.ib:Synchronized", CLOSED))
    assert check.measures(text)["answered_missed"] == 1


def test_a_connection_read_in_a_session_that_never_closed_is_reported(check):
    text = log((CONNECTING, COMPLETED), (CONNECTING, COMPLETED, CLOSED))
    assert check.measures(text)["unanswered_counted"] == 1


def test_a_session_still_open_is_not_judged(check):
    text = log((CONNECTING, COMPLETED, CLOSED), (CONNECTING, COMPLETED))
    assert check.measures(text) == {
        "answered_sessions": 1,
        "answered_missed": 0,
        "unanswered_counted": 0,
    }
    assert check.sessions("") == []


PROBING = CONNECTING.replace("clientId 1.", "clientId 99.")
PROBE_FAILED = FAILED.replace("paper", "gateway")


def closed(duration: str) -> str:
    return CLOSED.replace("15.2 s", duration)


@pytest.mark.parametrize(
    ("lines", "answered"),
    [
        # As robo QA of #287 saw it with the real jobs: the probe inside paper's session.
        ((CONNECTING, COMPLETED, PROBING, COMPLETED, closed("2.00 s"), closed("5.00 s")), 2),
        # Both at once, as a fresh `serve` starts them.
        ((CONNECTING, PROBING, COMPLETED, COMPLETED, closed("3.00 s"), closed("5.00 s")), 2),
        # One of the two fails: only its own session is taken back.
        ((CONNECTING, COMPLETED, PROBING, PROBE_FAILED, closed("4.00 s")), 1),
        ((CONNECTING, PROBING, FAILED, COMPLETED, closed("3.00 s")), 1),
        ((CONNECTING, PROBING, COMPLETED, FAILED, closed("3.00 s")), 1),
        ((CONNECTING, PROBING, FAILED, PROBE_FAILED), 0),
        # Paper is still at work: only the probe is judged.
        ((CONNECTING, COMPLETED, PROBING, COMPLETED, closed("2.00 s")), 1),
        ((CONNECTING, COMPLETED, PROBING, COMPLETED, closed("950 ms")), 1),
    ],
)
def test_two_jobs_with_a_session_open_at_once_are_told_apart(check, lines, answered):
    assert check.measures(log(lines)) == {
        "answered_sessions": answered,
        "answered_missed": 0,
        "unanswered_counted": 0,
    }


def test_main_prints_each_measure_the_check_bounds(check, tmp_path, capsys):
    path = tmp_path / "app.log"
    path.write_text(log((CONNECTING, COMPLETED, CLOSED)), encoding="utf-8")
    assert check.main([str(path)]) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    toml = (CHECKS / "gateway-answers-read-from-app-log.toml").read_text(encoding="utf-8")
    declared = tomllib.loads(toml)
    assert set(declared["measure"]) <= printed
    # devkit holds the check while that PC is off only if ssh's own message reaches it.
    assert declared["run"][0].startswith("ssh ")
    assert "2>&1" not in declared["run"][0].rsplit('"', 3)[-3]

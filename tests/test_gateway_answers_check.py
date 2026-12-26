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


def gateway(*lines: tuple[str, str]) -> str:
    """The gateway's log on that day, each line at so many hours, minutes and maybe seconds."""
    marks = {
        "start": ".> Starting IBC/IB gateway",
        "login": "2026-12-28 09:00:00:000 IBC: Login has completed",
        "stop": ".> Received SIGINT or SIGTERM. Shutting down IB Gateway.",
    }
    return "".join(
        f"2026-12-28T{f'{at}:00'[:8]}.123456789Z {marks[mark]}\n" for at, mark in lines
    )


# Back from an outage before the first session of `log`, and stopped again at the day's end.
STOPPED_SINCE = gateway(("14:00", "start"), ("14:01", "login"), ("20:00", "stop"))


def test_a_session_that_closed_after_data_is_answered_and_a_failed_one_is_not(check):
    text = log(
        (CONNECTING, FAILED),
        (CONNECTING, COMPLETED, CLOSED),
        (CONNECTING, COMPLETED, CLOSED, FAILED),
    )
    assert [answered for _, answered, _ in check.judged(text)] == [False, True, False]
    assert check.measures(text, STOPPED_SINCE) == counts(1)


def counts(answered: int, **wrong: int) -> dict[str, int]:
    none = dict.fromkeys(
        ("answered_missed", "unanswered_counted", "earlier_missed", "earlier_miscounted"), 0
    )
    return {"answered_sessions": answered, **none, **wrong}


def test_a_connection_line_worded_another_way_is_missed(check):
    """The gateway that answered is then judged as one that did not: the owner's symptom."""
    text = log((CONNECTING, "INFO:ib_async.ib:Synchronized", CLOSED))
    assert check.measures(text, STOPPED_SINCE) == counts(1, answered_missed=1, earlier_missed=1)


def test_a_recovery_that_forgets_an_earlier_gateway_is_reported(check, monkeypatch):
    """As before #285: only the newest gateway was asked, and only live."""
    monkeypatch.setattr(check.recovery, "answered", lambda *_args: False)
    text = log((CONNECTING, COMPLETED, CLOSED))
    assert check.measures(text, STOPPED_SINCE) == counts(1, earlier_missed=1)


def test_a_connection_read_in_a_session_that_never_closed_is_reported(check):
    text = log((CONNECTING, COMPLETED), (CONNECTING, COMPLETED, CLOSED))
    assert check.measures(text, STOPPED_SINCE)["unanswered_counted"] == 1
    # Alone on its gateway, it makes that one's outage read as answered too.
    first_only = gateway(
        ("14:00", "start"),
        ("14:01", "login"),
        ("15:10", "stop"),
        ("15:11", "start"),
        ("15:12", "login"),
        ("20:00", "stop"),
    )
    assert check.measures(text, first_only) == counts(1, unanswered_counted=1, earlier_miscounted=1)


@pytest.mark.parametrize(
    "gateway_log",
    [
        "",
        # The newest gateway, still up: it can be asked live.
        gateway(("14:00", "start"), ("14:01", "login")),
        # Stopped before the session, and up again only after it.
        gateway(
            ("14:00", "start"),
            ("14:01", "login"),
            ("14:30", "stop"),
            ("16:00", "start"),
            ("16:01", "login"),
            ("20:00", "stop"),
        ),
    ],
)
def test_the_check_waits_for_a_gateway_that_answered_and_was_stopped_again(check, gateway_log):
    text = log((CONNECTING, COMPLETED, CLOSED))
    assert check.measures(text, gateway_log) == counts(0)


def test_a_session_just_before_a_quick_restart_is_not_the_next_gateways(
    check, monkeypatch, tmp_path, capsys
):
    """On the restarts of 2026-12-24, one of them stopped again before any job used it."""
    restarts = importlib.import_module("gateway_restarts")
    # `main` moves it: this puts it back after the test.
    monkeypatch.setattr(check.recovery, "QA_STOP", check.recovery.QA_STOP)
    pair = log((CONNECTING, PROBING, COMPLETED, COMPLETED, closed("3.00 s"), closed("5.00 s")))
    pair += f"2026-12-28T15:00:06.123456789Z INFO:apscheduler.scheduler:{restarts.PAIR_OVER}\n"
    path = tmp_path / "pairs.log"
    path.write_text(pair + log((CONNECTING, FAILED)), encoding="utf-8")
    assert restarts.main([str(path)]) == 0
    printed = [line for line in capsys.readouterr().out.splitlines() if " = " in line]
    assert printed == ["credited_right = 5", "credited_elsewhere = 0", "gateways_misjudged = 0"]
    toml = (CHECKS / "session-credited-to-its-own-gateway.toml").read_text(encoding="utf-8")
    assert set(tomllib.loads(toml)["measure"]) == {line.split(" = ")[0] for line in printed}


def test_a_session_begun_while_the_gateway_was_logging_in_is_its_own(check):
    text = log((CONNECTING, *["INFO:waiting"] * 30, COMPLETED, CLOSED.replace("15.2", "32.0")))
    logging_in = gateway(("14:59", "start"), ("15:00:20", "login"), ("20:00", "stop"))
    assert check.measures(text, logging_in) == counts(1)


def test_a_session_still_open_is_not_judged(check):
    text = log((CONNECTING, COMPLETED, CLOSED), (CONNECTING, COMPLETED))
    assert check.measures(text, STOPPED_SINCE) == counts(1)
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
    text = log(lines)
    assert sum(good for _, good, _ in check.judged(text)) == answered
    found = check.measures(text, STOPPED_SINCE)
    assert (found["answered_missed"], found["unanswered_counted"]) == (0, 0)
    assert found["answered_sessions"] == answered


def test_main_prints_each_measure_the_check_bounds(check, tmp_path, capsys):
    path = tmp_path / "app.log"
    path.write_text(log((CONNECTING, COMPLETED, CLOSED)), encoding="utf-8")
    gateway_path = tmp_path / "gateway.log"
    gateway_path.write_text(STOPPED_SINCE, encoding="utf-8")
    assert check.main([str(path), str(gateway_path)]) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    toml = (CHECKS / "gateway-answers-read-from-app-log.toml").read_text(encoding="utf-8")
    declared = tomllib.loads(toml)
    assert set(declared["measure"]) <= printed
    # devkit holds the check while that PC is off only if ssh's own message reaches it.
    for command in declared["run"][:2]:
        assert command.startswith("ssh ")
        assert "2>&1" not in command.rsplit('"', 3)[-3]

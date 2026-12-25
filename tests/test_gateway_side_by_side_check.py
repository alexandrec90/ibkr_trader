"""`checks/gateway_side_by_side.py`: whether two sessions open at once are told apart."""

import importlib
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
PAPER = "INFO:ib_async.client:Connecting to ib-gateway:4004 with clientId 1..."
PROBE = PAPER.replace("clientId 1.", "clientId 99.")
COMPLETED = "INFO:ib_async.ib:Synchronization complete"
PAPER_FAILED = "ERROR:ibkr_trader.scheduler:scheduled job 'paper' failed"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("gateway_side_by_side")


def closed(duration: str) -> str:
    return (
        "INFO:ib_async.ib:Disconnecting from ib-gateway:4004, 117 B sent in 8 messages, "
        f"126 B received in 9 messages, session time {duration}s."
    )


def log(*lines: str) -> str:
    """The lines a second apart, from the open."""
    return "".join(
        f"2026-12-28T15:00:{second:02}.123456789Z {text}\n" for second, text in enumerate(lines)
    )


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        # The probe inside paper's session, both good.
        ((PAPER, PROBE, COMPLETED, closed("2.00 "), COMPLETED, closed("5.00 ")), (1, 0, 0)),
        # Paper's job then fails: its session is not answered, and nothing is misread.
        ((PROBE, PAPER, COMPLETED, closed("3.00 "), closed("3.00 "), PAPER_FAILED), (1, 0, 0)),
        # One after the other is no pair.
        ((PAPER, COMPLETED, closed("2.00 "), PROBE, COMPLETED, closed("2.00 ")), (0, 0, 0)),
        # A session opened before the part of the log that was read.
        ((closed("30.0 "), PROBE, COMPLETED, closed("950 m")), (0, 0, 0)),
        # Two sessions of one job, which the reading cannot hold apart.
        ((PAPER, PAPER, COMPLETED, closed("2.00 "), closed("4.00 ")), (1, 1, 0)),
        # A completed connection worded another way.
        ((PAPER, "INFO:ib_async.ib:Synchronized", closed("2.00 ")), (0, 0, 1)),
        ((), (0, 0, 0)),
    ],
)
def test_measures(check, lines, expected):
    assert tuple(check.measures(log(*lines)).values()) == expected


def test_main_prints_each_measure_the_check_bounds(check, tmp_path, capsys):
    path = tmp_path / "app.log"
    path.write_text(log(PAPER, COMPLETED, closed("2.00 ")), encoding="utf-8")
    assert check.main([str(path)]) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    declared = tomllib.loads(
        (CHECKS / "gateway-probe-and-paper-told-apart.toml").read_text(encoding="utf-8")
    )
    assert set(declared["measure"]) <= printed
    assert declared["case"] in declared["measure"]

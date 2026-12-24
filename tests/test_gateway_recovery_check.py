"""`checks/gateway_recovery.py`: whether the gateway QA stopped came back by itself."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "checks" / "gateway_recovery.py"
spec = importlib.util.spec_from_file_location("gateway_recovery_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

DOWN = {"Running": False, "StartedAt": "2026-12-24T19:09:42.07Z"}
BACK = {"Running": True, "StartedAt": "2026-12-24T19:30:12.5Z"}


def paper(failures: int) -> dict:
    return {"consecutive_failures": failures, "interval_seconds": 900.0, "last_run": None}


def test_recovered_is_a_gateway_started_after_the_stop():
    assert check.recovered(BACK)
    assert not check.recovered(DOWN)
    assert not check.recovered({**BACK, "Running": False})
    assert not check.recovered({**DOWN, "Running": True})  # the start before the stop


def test_overdue_only_past_the_limit_and_only_while_down():
    assert check.failing_minutes(paper(0)) == 0
    assert not check.overdue(DOWN, paper(6))  # five intervals: 75 minutes, not past them
    assert check.overdue(DOWN, paper(7))
    assert not check.overdue(BACK, paper(7))


@pytest.mark.parametrize(
    ("state", "failures", "expected"), [(BACK, 0, (1, 0)), (DOWN, 1, (0, 0)), (DOWN, 7, (0, 1))]
)
def test_main_prints_the_measures(monkeypatch, capsys, state, failures, expected):
    answers = {
        "inspect": json.dumps([{"State": state}]),
        "exec": json.dumps({"jobs": {"paper": paper(failures)}}),
    }
    monkeypatch.setattr(check, "_docker", lambda *argv: answers[argv[0]])
    assert check.main() == 0
    out = capsys.readouterr().out
    assert f"gateway_recovered = {expected[0]}\n" in out
    assert f"gateway_overdue = {expected[1]}\n" in out

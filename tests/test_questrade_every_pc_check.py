"""`checks/questrade_every_pc.py`, the measure behind `checks/questrade-every-pc.toml`."""

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "questrade_every_pc.py"
spec = importlib.util.spec_from_file_location("questrade_every_pc_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

GOOD = "TFSA ...282  equity CAD 10,000\n5 active account(s)\n"


@pytest.mark.parametrize(
    ("code", "out", "state"),
    [
        (0, GOOD, "working"),
        (0, "0 active account(s)\n", "failing"),
        (1, "error: login failed\n", "failing"),
        (255, "ssh: connect to host: timed out\n", "off"),
    ],
)
def test_judge(code, out, state):
    assert check.judge(code, out)[0] == state


def test_no_balance_is_repeated():
    assert "10,000" not in check.judge(0, GOOD)[1] + check.judge(1, GOOD)[1]


def test_main_counts_every_pc_and_asks_a_failing_one_twice(monkeypatch, capsys):
    asked = []

    def run(argv):
        asked.append(argv)
        if "alex-pc" in argv:
            return 255, ""
        return (1, "error: no") if "desktop-ml5f3pj" in argv else (0, GOOD)

    monkeypatch.setattr(check, "run", run)
    monkeypatch.setattr(check.time, "sleep", lambda _: None)
    monkeypatch.setattr(check.socket, "gethostname", lambda: "DESKTOP-B9FC8VP")

    assert check.main() == 0
    out = capsys.readouterr().out
    assert "pcs_working = 2\npcs_failing = 1" in out
    assert len(asked) == 5
    assert all(argv[-1].endswith("check") for argv in asked)
    assert sum("ssh" not in argv for argv in asked) == 1


def test_run_reports_a_pc_that_never_answers(monkeypatch):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(check.subprocess, "run", hang)
    assert check.judge(*check.run(["x"]))[0] == "failing"


def test_run_reads_both_streams_of_a_real_command():
    code, out = check.run(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); exit(3)"]
    )
    assert code == 3 and "out" in out and "err" in out


def test_the_check_bounds_what_the_script_prints():
    spec = tomllib.loads((REPO_ROOT / "checks" / "questrade-every-pc.toml").read_text("utf-8"))
    assert set(spec["measure"]) == {"pcs_working", "pcs_failing"}
    assert "questrade_every_pc.py" in spec["run"][0]

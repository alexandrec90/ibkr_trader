"""`checks/gateway_jobs_switch.py`: whether both jobs that use the gateway are switched on."""

import importlib
import json
import subprocess
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("gateway_jobs_switch")


def config(gateway: bool = True, **settings: str) -> dict:
    services: dict = {"app": {"environment": {"TIINGO_API_KEY": "hunter2", **settings}}}
    if gateway:
        services["ib-gateway"] = {}
    return {"services": services}


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (config(GATEWAY_WATCH_ENABLED="true"), (True, True)),
        (config(gateway_watch_enabled="1"), (True, True)),
        # desktop-b9fc8vp on 2026-12-25: paper trades and the probe is not set.
        (config(), (False, True)),
        (config(GATEWAY_WATCH_ENABLED="false"), (False, True)),
        (config(gateway=False, GATEWAY_WATCH_ENABLED="true"), (True, False)),
    ],
)
def test_each_job_is_read_from_its_own_setting(check, given, expected):
    assert tuple(check.switches(given).values()) == expected


@pytest.mark.parametrize(("setting", "on"), [("true", 1), ("false", 0)])
def test_main_prints_the_switch_and_no_secret(check, monkeypatch, capsys, setting, on):
    out = json.dumps(config(GATEWAY_WATCH_ENABLED=setting))
    done = subprocess.CompletedProcess(check.CONFIG, 0, out, "")
    monkeypatch.setattr(check.subprocess, "run", lambda *_args, **_kwargs: done)
    assert check.main() == 0
    printed = capsys.readouterr().out
    assert f"on = {on}" in printed.splitlines()
    assert "hunter2" not in printed


def test_a_compose_that_cannot_answer_is_not_a_switch_that_is_off(check, monkeypatch, capsys):
    done = subprocess.CompletedProcess(check.CONFIG, 1, "", "no such file")
    monkeypatch.setattr(check.subprocess, "run", lambda *_args, **_kwargs: done)
    with pytest.raises(SystemExit, match="exit 1"):
        check.main()
    assert "on = " not in capsys.readouterr().out


def test_every_check_that_needs_both_jobs_reads_both_switches():
    """The checks waited for two sessions at once while the probe was off, so for ever."""
    waiting = {}
    for path in CHECKS.glob("*.toml"):
        declared = tomllib.loads(path.read_text(encoding="utf-8"))
        if declared.get("case") == "side_by_side":
            waiting[path.stem] = declared["owner_switch"]
    assert len(waiting) == 3
    for commands in waiting.values():
        assert len(commands) == 1
        assert commands[0].endswith(r'"python -" < "{checkout}\checks\gateway_jobs_switch.py"')

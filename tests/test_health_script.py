"""`scripts/health.py`: the half-hourly run that keeps the shared Questrade login alive."""

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ibkr_trader.advisory import session
from ibkr_trader.config import Settings

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "health.py"
spec = importlib.util.spec_from_file_location("ibkr_health", SCRIPT)
assert spec is not None and spec.loader is not None
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


@pytest.fixture
def host(monkeypatch, tmp_path):
    """The login PC, with `answers(stdout)` setting what the session command prints."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(health.socket, "gethostname", lambda: health.HOST.upper())
    seen = []

    def answers(stdout, stderr="", code=0):
        def run(argv, **kwargs):
            seen.append((argv, kwargs))
            return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

        monkeypatch.setattr(health.subprocess, "run", run)
        return seen

    return answers


def test_it_names_the_same_pc_and_checkout_as_the_app():
    assert health.HOST == Settings.model_fields["questrade_host"].default
    assert health.TASK.as_posix().startswith(session.CHECKOUT + "/")


def test_a_live_login_is_healthy_and_its_token_is_not_printed(host, capsys, tmp_path):
    said = json.dumps({"session": {"access_token": "hidden"}, "spent": False})
    seen = host(f"[questrade] ibkr-trader questrade session\n{said}\n")

    assert health.main() == 0
    assert seen[0][0][-1] == "session"
    written = (tmp_path / "logs" / "runtime-health.json").read_text()
    assert "hidden" not in capsys.readouterr().out + written


def test_a_refused_login_is_one_stable_finding(host, capsys):
    host(json.dumps({"error": "login failed (HTTP 400 from /oauth2/token: Bad Request)"}))
    assert health.main() == 1
    assert "FAILED questrade-login - login failed" in capsys.readouterr().out


@pytest.mark.parametrize("why", ["cannot reach /oauth2/token: timed out", "HTTP 503 from /x: "])
def test_questrade_being_away_is_not_a_finding(host, why):
    host(json.dumps({"error": f"login failed ({why})"}))
    assert health.main() == 0


def test_ask_gives_the_error_or_nothing(host):
    host('{"session": {}, "spent": false}')
    assert health.ask() == ""
    host('{"error": "no"}')
    assert health.ask() == "no"


def test_a_command_that_broke_is_a_finding(host, capsys):
    host("", stderr="Traceback\nModuleNotFoundError: No module named 'typer'\n", code=1)
    assert health.main() == 1
    assert "ModuleNotFoundError" in capsys.readouterr().out


def test_a_command_that_never_ends_is_a_finding(host, monkeypatch):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    host("")
    monkeypatch.setattr(health.subprocess, "run", hang)
    assert health.main() == 1


def test_any_other_pc_has_nothing_to_watch(host, monkeypatch):
    seen = host("")
    monkeypatch.setattr(health.socket, "gethostname", lambda: "alex-pc")
    assert health.main() == 0
    assert seen == []

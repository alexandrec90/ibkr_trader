"""`checks/app_log_read.py`, and the ssh command of the checks that read `app`'s log."""

import importlib
import subprocess
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
READERS = {
    "gateway-answers-read-from-app-log",
    "gateway-probe-and-paper-told-apart",
    "overlapping-sessions-judged-over-ssh",
    "side-by-side-sessions-in-real-app-log",
}
LOGS = "docker logs --timestamps --since 100h ibkr_trader-app-1 2>&1"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("app_log_read")


def test_every_check_that_reads_the_app_log_is_found(check):
    assert set(check.commands(CHECKS)) == READERS


@pytest.mark.parametrize("name", sorted(READERS))
def test_the_command_is_quoted_for_cmd_on_both_pcs(check, name):
    """The stack PC's ssh login starts `cmd`, which knows double quotes alone: in single ones
    the command was `'docker`, and the check failed as soon as that PC answered (#291)."""
    command = check.commands(CHECKS)[name]
    assert "'" not in command
    # Windows programs read `""` inside quotes as one quote: this is what reaches that PC.
    remote = command.split("desktop-b9fc8vp ", 1)[1].rsplit(" > ", 1)[0]
    assert remote[0] == remote[-1] == '"'
    assert remote[1:-1].replace('""', '"') == f'cmd /c "{LOGS}"'
    # Here `cmd` flips at each quote. The streams must be joined there, not here.
    assert command[: command.index("2>&1")].count('"') % 2 == 1


def test_only_the_pc_and_the_container_are_changed(check, monkeypatch, tmp_path):
    command = 'ssh -n desktop-b9fc8vp "docker logs ibkr_trader-app-1 2>&1" > "{work}/app.log"'
    monkeypatch.setattr(check, "own_address", lambda _host: "100.64.0.9")
    line = check.sent_here(command, "this-pc", "some-db-1", tmp_path)
    assert line.startswith("ssh -o StrictHostKeyChecking=no ")
    # The name alone resolves to a link-local address first, where sshd does not listen: with
    # a `ConnectTimeout`, Windows' ssh stops there, "Connection refused" (#292).
    assert " -o HostName=100.64.0.9 " in line
    assert line.endswith(f'-n this-pc "docker logs some-db-1 2>&1" > "{tmp_path}/app.log"')


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [
        (["172.29.128.1", "192.168.0.139", "100.85.216.78"], "100.85.216.78"),
        (["100.128.0.1", "192.168.0.139"], "this-pc"),  # just past the tailnet's range
        ([], "this-pc"),
    ],
)
def test_this_pc_is_reached_at_its_tailnet_address(check, monkeypatch, resolved, expected):
    monkeypatch.setattr(check.socket, "gethostbyname_ex", lambda host: (host, [], resolved))
    assert check.own_address("this-pc") == expected


def test_a_name_that_does_not_resolve_is_left_to_ssh(check, monkeypatch):
    def fails(_host):
        raise OSError("no such host")

    monkeypatch.setattr(check.socket, "gethostbyname_ex", fails)
    assert check.own_address("this-pc") == "this-pc"


@pytest.mark.parametrize(
    ("before", "got", "after", "expected"),
    [
        (["a", "b"], ["a", "b"], ["a", "b"], True),
        (["a", "b"], ["b", "c"], ["b", "c", "d"], True),  # `a` is too old by now
        (["a", "b"], ["b"], ["a", "b"], False),
        (["a", "b"], ["''docker' is not recognized"], ["a", "b"], False),
        ([], [], [], False),
    ],
)
def test_a_log_is_whole_when_no_line_still_there_is_missing(check, before, got, after, expected):
    assert check.whole(before, got, after) is expected


@pytest.mark.parametrize(
    ("container", "code", "good", "bad"),
    [("db-1", 0, len(READERS), 0), ("db-1", 1, 0, len(READERS)), ("", 0, 0, 0)],
)
def test_main_counts_the_commands(check, monkeypatch, tmp_path, capsys, container, code, good, bad):
    def docker(*args):
        return ["a line"] if args[0] == "logs" else [container] if container else []

    def run(line, **_):
        name = next(one for one in READERS if one in line)
        (tmp_path / name / "app.log").write_text("a line\n", encoding="utf-8")
        return subprocess.CompletedProcess(line, code)

    monkeypatch.setattr(check, "docker", docker)
    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.main([str(tmp_path)]) == 0
    printed = dict(
        line.split(" = ") for line in capsys.readouterr().out.splitlines() if " = " in line
    )
    assert printed == {"commands_read": str(good), "commands_not_read": str(bad)}
    toml = (CHECKS / "app-log-read-through-ssh-login.toml").read_text(encoding="utf-8")
    bounds = tomllib.loads(toml)["measure"]
    assert set(bounds) == set(printed)
    assert bounds["commands_read"]["min"] == len(READERS)  # a check added later is measured too

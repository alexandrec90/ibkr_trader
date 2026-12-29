"""The one Questrade login every PC shares. No test opens SSH or touches the network."""

import io
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ibkr_trader import cli
from ibkr_trader.advisory import questrade as qt
from ibkr_trader.advisory import commands, service, session
from ibkr_trader.config import get_settings

HOST = "always-on"
SERVER = "https://api05.iq.questrade.com/"


@pytest.fixture
def questrade(monkeypatch):
    """Questrade's login: each token in `good` works once and is answered with the next."""
    good, spent = {"tok-1"}, []

    def transport(url, headers):
        token = url.rsplit("refresh_token=", 1)[1]
        spent.append(token)
        if token not in good:
            raise qt.QuestradeError("HTTP 400 from /oauth2/token: Bad Request")
        good.discard(token)
        new = f"{token}-next"
        good.add(new)
        return {
            "access_token": f"access-{len(spent)}",
            "api_server": SERVER,
            "refresh_token": new,
            "expires_in": 1800,
        }

    login = qt.QuestradeClient.login
    monkeypatch.setattr(
        qt.QuestradeClient,
        "login",
        staticmethod(lambda store, token: login(store, token, transport)),
    )
    transport.good, transport.spent = good, spent
    return transport


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The host's home, whose main checkout holds the token."""
    home = tmp_path / "home"
    (home / session.CHECKOUT).mkdir(parents=True)
    env = home / session.CHECKOUT / ".env"
    env.write_text("QUESTRADE_TOKEN=tok-1\n")
    monkeypatch.setattr(session.Path, "home", classmethod(lambda cls: home))
    return env


@pytest.fixture
def laptop(tmp_path):
    env = tmp_path / "laptop.env"
    env.write_text("A=1\nQUESTRADE_TOKEN=\n")
    return env


def to_host(argv, stdin):
    """SSH, answered by the real host side."""
    assert argv[-2] == HOST and argv[-1].endswith("questrade-task.py session")
    offered, refused = stdin.splitlines()
    return 0, f"[questrade] ibkr-trader\n{session.answer(offered, refused)}\n", ""


def down(argv, stdin):
    return 255, "", "ssh: connect to host always-on port 22: timed out\n"


# --- the host ----------------------------------------------------------------------------


def test_two_pcs_share_one_login(host, laptop, questrade):
    first = session.obtain(HOST, laptop, to_host)
    second = session.obtain(HOST, laptop, to_host)

    assert first == second
    assert questrade.spent == ["tok-1"]
    assert host.read_text() == "QUESTRADE_TOKEN=tok-1-next\n"
    assert laptop.read_text() == "A=1\nQUESTRADE_TOKEN=\n"


def test_a_session_about_to_end_is_replaced(host, questrade):
    session.host_session()
    path = session.Path.home() / session.SESSION_FILE
    kept = json.loads(path.read_text())
    path.write_text(json.dumps({**kept, "expires_at": time.time() + 60}))

    session.host_session()

    assert questrade.spent == ["tok-1", "tok-1-next"]


def test_a_session_questrade_cancelled_is_replaced_once(host, laptop, questrade):
    """Every PC holding the cancelled one asks, and only the first ask is a new login."""
    dead = session.obtain(HOST, laptop, to_host).access_token
    first = session.obtain(HOST, laptop, to_host, refused=dead)
    second = session.obtain(HOST, laptop, to_host, refused=dead)
    assert first == second and first.access_token != dead
    assert questrade.spent == ["tok-1", "tok-1-next"]


def test_an_unreadable_kept_session_is_a_new_login(host, questrade):
    path = session.Path.home() / session.SESSION_FILE
    path.parent.mkdir()
    path.write_text('{"api_server": 1')
    assert session.host_session()[0].access_token == "access-1"


def test_pcs_asking_at_once_spend_one_token(host, questrade):
    threads = [threading.Thread(target=session.host_session) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert questrade.spent == ["tok-1"]


def test_a_lock_left_by_a_killed_process_is_taken_over(tmp_path):
    lock = tmp_path / "x.lock"
    lock.touch()
    old = time.time() - session.LOCK_STALE_SECONDS - 1
    os.utime(lock, (old, old))
    with session._locked(lock):
        assert lock.exists()
    assert not lock.exists()


def test_the_host_itself_uses_its_main_checkout_not_the_one_it_runs_in(
    host, laptop, questrade, monkeypatch
):
    monkeypatch.setattr(session.socket, "gethostname", lambda: HOST.upper())
    session.obtain(HOST, laptop, down)
    assert "tok-1-next" in host.read_text()


# --- a token pasted on any PC --------------------------------------------------------------


def test_a_token_pasted_elsewhere_revives_a_dead_login(host, laptop, questrade):
    questrade.good.clear()
    questrade.good.add("pasted")
    laptop.write_text("A=1\nQUESTRADE_TOKEN=pasted\n")

    session.obtain(HOST, laptop, to_host)

    assert host.read_text() == "QUESTRADE_TOKEN=pasted-next\n"
    assert laptop.read_text() == "A=1\nQUESTRADE_TOKEN=\n"  # spent, so no longer offered


def test_a_working_login_leaves_an_offered_token_alone(host, laptop, questrade):
    laptop.write_text("QUESTRADE_TOKEN=pasted\n")
    session.obtain(HOST, laptop, to_host)
    assert questrade.spent == ["tok-1"]
    assert laptop.read_text() == "QUESTRADE_TOKEN=pasted\n"


def test_no_working_token_anywhere_says_how_to_get_one(host, laptop, questrade):
    questrade.good.clear()
    with pytest.raises(qt.QuestradeError, match="New manual authorization") as caught:
        session.obtain(HOST, laptop, to_host)
    assert "tok-1" not in str(caught.value)

    host.write_text("QUESTRADE_TOKEN=\n")
    with pytest.raises(qt.QuestradeError, match="not set on any PC"):
        session.obtain(HOST, laptop, to_host)


# --- a host out of reach -------------------------------------------------------------------


def test_with_the_host_away_a_pc_uses_its_own_token(laptop, questrade):
    laptop.write_text("QUESTRADE_TOKEN=tok-1\n")
    assert session.obtain(HOST, laptop, down).access_token == "access-1"
    assert laptop.read_text() == "QUESTRADE_TOKEN=tok-1-next\n"


def test_with_the_host_away_and_no_token_it_names_the_host(laptop):
    with pytest.raises(qt.QuestradeError, match="always-on did not answer .*timed out"):
        session.obtain(HOST, laptop, down)


def test_ssh_that_never_returns_is_a_host_out_of_reach():
    def hang(argv, stdin):
        raise session.subprocess.TimeoutExpired(argv, 1)

    with pytest.raises(session.HostUnreachable, match="TimeoutExpired"):
        session.ask_host(HOST, "", hang)


def test_the_offered_token_is_never_on_the_command_line():
    seen = []

    def run(argv, stdin):
        seen.append((argv, stdin))
        return down(argv, stdin)

    with pytest.raises(session.HostUnreachable):
        session.ask_host(HOST, "pasted", run)
    argv, stdin = seen[0]
    assert stdin == "pasted\n\n" and "pasted" not in " ".join(argv)


@pytest.mark.parametrize("server", ["http://api05.iq.questrade.com/", "https://evil.test/"])
def test_a_server_that_is_not_questrades_is_refused(server):
    said = {"api_server": server, "access_token": "a", "expires_at": 1.0}
    line = json.dumps({"session": said, "spent": False})
    with pytest.raises(qt.QuestradeError, match="not Questrade"):
        session.ask_host(HOST, "", lambda argv, stdin: (0, line, ""))


def test_ssh_passes_the_offer_and_gives_back_both_streams(monkeypatch):
    monkeypatch.setattr(session, "ssh_program", lambda: sys.executable)
    code = "import sys; print(sys.stdin.read().strip()); print('why', file=sys.stderr); exit(4)"

    exit_code, out, err = session._ssh(["ssh", "-c", code], "offered\n")

    assert (exit_code, out.strip(), err.strip()) == (4, "offered", "why")


@pytest.mark.parametrize(
    ("system", "remote", "installed", "gits"),
    [
        ("nt", "100.1.1.1 1 2 22", True, True),
        ("nt", "", True, False),  # from the PC's own desktop
        ("nt", "100.1.1.1 1 2 22", False, False),
        ("posix", "100.1.1.1 1 2 22", True, False),
    ],
)
def test_gits_ssh_is_used_only_from_inside_an_ssh_login(
    tmp_path, monkeypatch, system, remote, installed, gits
):
    """Windows' ssh never returned there, so every PC the check reached over SSH hung."""
    git_ssh = tmp_path / "Git" / "usr" / "bin" / "ssh.exe"
    if installed:
        git_ssh.parent.mkdir(parents=True)
        git_ssh.touch()
    monkeypatch.setattr(session, "os", SimpleNamespace(name=system, environ=os.environ))
    monkeypatch.setenv("SSH_CONNECTION", remote)
    monkeypatch.setattr(
        session.shutil, "which", lambda _: str(tmp_path / "Git" / "cmd" / "git.exe")
    )
    assert session.ssh_program() == (str(git_ssh) if gits else "ssh")


# --- the seams -----------------------------------------------------------------------------


@pytest.fixture
def _shared(monkeypatch):
    monkeypatch.setenv("QUESTRADE_HOST", HOST)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_a_plan_connects_on_the_shared_session(_shared, laptop, monkeypatch):
    shared = qt.Session(SERVER, "access-9", 1.0)
    monkeypatch.setattr(session, "obtain", lambda host, env: shared)
    monkeypatch.setattr(qt.QuestradeClient, "live", lambda self: True)
    client = service.connect(laptop)
    assert (client.api_server, client.access_token) == (SERVER, "access-9")


def test_a_plan_replaces_a_session_questrade_refuses(_shared, laptop, monkeypatch):
    asked = []

    def obtain(host, env, refused=""):
        asked.append(refused)
        return qt.Session(SERVER, f"access-{len(asked)}", 1.0)

    monkeypatch.setattr(session, "obtain", obtain)
    monkeypatch.setattr(qt.QuestradeClient, "live", lambda self: False)
    assert service.connect(laptop).access_token == "access-2"
    assert asked == ["", "access-1"]


def test_a_plan_says_why_there_is_no_session(_shared, laptop, monkeypatch):
    def refuse(host, env):
        raise qt.QuestradeError("always-on did not answer")

    monkeypatch.setattr(session, "obtain", refuse)
    with pytest.raises(service.PlanError, match="did not answer"):
        service.connect(laptop)


def test_the_session_command_reads_the_offer_and_prints_one_json_line(host, questrade):
    questrade.good.clear()
    questrade.good.add("pasted")
    result = CliRunner().invoke(cli.app, ["questrade", "session"], input="pasted\n")
    said = json.loads(result.stdout)
    assert said["spent"] is True and said["session"]["access_token"] == "access-2"


def test_the_session_command_answers_a_blank_offer(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    monkeypatch.setattr(session, "answer", lambda offered, refused: f"offered {offered!r}")
    commands.questrade_session()
    assert capsys.readouterr().out == "offered ''\n"


def test_a_pc_knows_itself_whatever_the_case(monkeypatch):
    monkeypatch.setattr(session.socket, "gethostname", lambda: "ALWAYS-ON")
    assert session.is_host(HOST)
    assert not session.is_host("laptop")


def test_a_session_never_shows_its_token_in_a_log():
    assert "access-9" not in repr(qt.Session(SERVER, "access-9", 1.0))

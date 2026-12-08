"""`scripts/db-upgrade.py`: the CLI devkit's fix pass migrates this database by.

Alembic and the socket are stubbed: what is asserted is the exit code the pass reads
for each state of the database, and that nothing is applied on `--check`.
"""

from __future__ import annotations

import importlib.util
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"


def load_script(name: str) -> ModuleType:
    path = SCRIPT_DIR / name
    module_name = f"_test_db_{path.stem.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


up = load_script("db-upgrade.py")


@pytest.fixture
def db(monkeypatch, tmp_path):
    """The database reachable, Alembic answering from `answers`, every call kept."""
    world = {
        "up": up.ANSWERS,
        "answers": {
            ("current",): (["INFO  [alembic.runtime.migration] Context impl PostgresqlImpl."], 0),
            ("heads",): (["f7b8c9d0e1f2 (head)"], 0),
            ("upgrade", "head"): (["INFO  [alembic.runtime.migration] Running upgrade"], 0),
        },
        "ran": [],
        "bounds": [],
    }

    def alembic(url, *args, timeout=up.ALEMBIC_TIMEOUT, read_only=False):
        world["ran"].append(args)
        world["bounds"].append((timeout, read_only))
        return world["answers"][args]

    monkeypatch.setattr(up, "probe", lambda url: world["up"])
    monkeypatch.setattr(up, "alembic", alembic)
    monkeypatch.setattr(up, "ARTIFACT", tmp_path / "artifacts" / "tasks" / "db-upgrade.log")
    monkeypatch.setattr(up, "REPO_ROOT", tmp_path)
    return world


def test_the_default_database_is_the_one_db_revision_diffs_against(tmp_path):
    """Two copies of one URL: an upgrade of a different database than autogenerate reads
    would leave the drift this script exists to remove."""
    revision = load_script("db-revision.py")
    assert up.DEFAULT_DATABASE_URL == revision.DEFAULT_DATABASE_URL
    env = {"DATABASE_URL": "postgresql://real/url"}
    assert up.database_url(env, tmp_path) == "postgresql://real/url"
    assert up.database_url({}, tmp_path) == up.DEFAULT_DATABASE_URL
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://u:p@file/db\n", encoding="utf-8")
    for env in ({}, {"DATABASE_URL": "postgresql://real/url"}):
        assert up.database_url(env, tmp_path) == revision.database_url(env, tmp_path)


def test_the_env_file_is_read_when_the_environment_names_no_database(tmp_path):
    """Regression (devkit ledger a7f7c321): the fix pass runs this with no `.env`
    loaded, and the script handed Alembic the default's `trader:trader`, overriding the
    real password `Settings` would have read from `.env`. The server refused it."""
    (tmp_path / ".env").write_text(
        '# db\nOTHER=1\nDATABASE_URL="postgresql+psycopg://trader:real@127.0.0.1:5433/x"\n',
        encoding="utf-8",
    )
    assert up.database_source({}, tmp_path) == (
        "postgresql+psycopg://trader:real@127.0.0.1:5433/x",
        ".env",
    )
    env = {"DATABASE_URL": "postgresql://env/db"}
    assert up.database_source(env, tmp_path) == ("postgresql://env/db", "the environment")


def test_a_missing_or_blank_env_file_entry_falls_back_to_the_default(tmp_path):
    expected = (up.DEFAULT_DATABASE_URL, "the built-in default")
    assert up.database_source({}, tmp_path / "missing") == expected
    (tmp_path / ".env").write_text("DATABASE_URL=\n", encoding="utf-8")
    assert up.database_source({}, tmp_path) == expected
    assert up.database_source({"DATABASE_URL": ""}, tmp_path) == expected


def test_refused_reads_the_servers_credential_refusal():
    said = 'FATAL:  password authentication failed for user "trader"'
    assert up.refused(["psycopg.OperationalError: connection failed", said])
    assert not up.refused(["connection refused"])
    assert not up.refused([])


def test_a_refused_credential_is_a_failure_that_names_the_url_source(db, capsys):
    """Not "cannot tell": the server is up and answering, and waiting cures nothing.
    Exiting 2 would let the database fall behind in silence, so it is filed -- by a line
    that says what was refused instead of only "alembic current exited 1"."""
    db["answers"][("current",)] = (
        ['FATAL:  password authentication failed for user "trader"'],
        1,
    )
    assert up.check("postgresql://u:p@h/x", "the built-in default") == up.FAILED
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith(
        "error: alembic current exited 1: the database refused the password in "
        "DATABASE_URL from the built-in default -- details in "
    )
    assert "password authentication failed" in up.ARTIFACT.read_text(encoding="utf-8")


def test_main_resolves_the_url_from_the_env_file(db, monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://u:real@h:5433/x\n", "utf-8")
    seen = []
    monkeypatch.setattr(up, "check", lambda url, where: seen.append((url, where)) or 0)
    assert up.main(["--check"]) == 0
    assert seen == [("postgresql://u:real@h:5433/x", ".env")]


def test_address_reads_the_host_and_port_out_of_a_driver_url():
    assert up.address(up.DEFAULT_DATABASE_URL) == ("127.0.0.1", 5433)
    assert up.address("postgresql://u:p@db/x") == ("db", 5432)


def serve_once(reply: bytes | None) -> tuple[int, threading.Thread, list[bytes]]:
    """A one-connection server on a free port: it reads the client's request, then sends
    `reply` and closes, or closes at once when `reply` is None. What it read is kept."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    heard: list[bytes] = []

    def run() -> None:
        with server:
            conn, _ = server.accept()
            with conn:
                if reply is not None:
                    heard.append(conn.recv(8))
                    conn.sendall(reply)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return server.getsockname()[1], thread, heard


def test_probe_is_absent_where_nothing_listens():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"postgresql://u:p@127.0.0.1:{port}/x"
    assert up.probe(url, timeout=0.5) == up.ABSENT
    assert not up.reachable(url, timeout=0.5)


@pytest.mark.parametrize("reply", [b"N", b"S"])
def test_probe_answers_where_a_postgres_replies_to_the_ssl_request(reply):
    port, thread, heard = serve_once(reply)
    url = f"postgresql://u:p@127.0.0.1:{port}/x"
    assert up.probe(url, timeout=2) == up.ANSWERS
    thread.join(2)
    assert heard == [bytes([0, 0, 0, 8, 4, 210, 22, 47])]


def test_a_listener_that_closes_without_answering_is_silent_not_reachable():
    """Docker Desktop's dead forward after an unclean engine restart (devkit fc1f3937):
    the accept succeeds, and Alembic then died on "server closed the connection"."""
    port, thread, _ = serve_once(None)
    url = f"postgresql://u:p@127.0.0.1:{port}/x"
    assert up.probe(url, timeout=2) == up.SILENT
    thread.join(2)


def test_a_listener_that_never_answers_is_silent():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert up.probe(f"postgresql://u:p@127.0.0.1:{port}/x", timeout=0.5) == up.SILENT


def test_reachable_is_true_only_where_postgres_answers():
    port, thread, _ = serve_once(b"N")
    assert up.reachable(f"postgresql://u:p@127.0.0.1:{port}/x", timeout=2)
    thread.join(2)


def test_the_unreachable_message_names_the_dead_forward_and_its_remedy():
    url = up.DEFAULT_DATABASE_URL
    silent = up.unreachable_message(up.SILENT, url)
    assert "127.0.0.1:5433" in silent and "docker compose restart db" in silent
    assert "is `db` up?" in up.unreachable_message(up.ABSENT, url)


def test_revisions_reads_ids_and_ignores_alembics_log_lines():
    lines = [
        "INFO  [alembic.runtime.migration] Will assume transactional DDL.",
        "f7b8c9d0e1f2 (head)",
        "a1b2c3d4e5f6 (head) (mergepoint)",
    ]
    assert up.revisions(lines) == {"f7b8c9d0e1f2", "a1b2c3d4e5f6"}


def test_verdict_is_current_only_on_every_head():
    assert up.verdict({"a"}, {"a"}) == up.CURRENT
    assert up.verdict(set(), {"a"}) == up.BEHIND, "an empty database is behind"
    assert up.verdict({"a"}, {"a", "b"}) == up.BEHIND


def test_alembic_runs_through_the_venv_as_a_module(tmp_path):
    assert up.alembic_argv("current", root=tmp_path)[1:] == ["-m", "alembic", "current"]


def test_python_exe_prefers_the_venv_and_falls_back_to_the_running_interpreter(tmp_path):
    assert up.python_exe(tmp_path) == sys.executable
    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    assert up.python_exe(tmp_path) == str(venv_python)


def test_alembic_hands_it_the_url_and_keeps_only_non_blank_output(monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs["env"]
        return SimpleNamespace(stdout="f7b8c9d0e1f2 (head)\n\n", stderr="  \nwarn\n", returncode=4)

    monkeypatch.setattr(up.subprocess, "run", run)
    assert up.alembic("postgresql://u:p@h/x", "heads") == (["f7b8c9d0e1f2 (head)", "warn"], 4)
    assert seen["argv"][-2:] == ["alembic", "heads"]
    assert seen["env"]["DATABASE_URL"] == "postgresql://u:p@h/x"


def test_an_alembic_that_runs_past_its_timeout_says_so(monkeypatch):
    seen = []

    def run(argv, **kwargs):
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(up.subprocess, "run", run)
    assert up.alembic("postgresql://u:p@h/x", "current") == (
        [f"ran past {up.ALEMBIC_TIMEOUT}s"],
        up.TIMED_OUT,
    )
    assert up.alembic("postgresql://u:p@h/x", "current", timeout=7) == (["ran past 7s"], 124)
    assert seen == [up.ALEMBIC_TIMEOUT, 7]


def test_the_checks_bounds_fit_inside_devkits():
    """Regression (devkit ledger 657beb1f): each `--check` Alembic call could take 600 s
    under devkit's 120 s bound for the whole run, so a hang was killed from outside with
    "ran past 120s", no step named and no artifact written. Two calls and the probe's
    connect and reply must finish first, with room for the interpreters to start."""
    probe = 2 * up.CONNECT_TIMEOUT
    assert 2 * up.CHECK_STEP_TIMEOUT + probe <= up.DEVKIT_CHECK_TIMEOUT - 10


def test_alembic_env_bounds_the_connection_and_a_read_only_calls_statements():
    base = {"PATH": "p", "PGOPTIONS": "-c search_path=x"}
    env = up.alembic_env("postgresql://u:p@h/x", base=base)
    assert env["DATABASE_URL"] == "postgresql://u:p@h/x"
    assert env["PGCONNECT_TIMEOUT"] == up.CONNECT_ENV["PGCONNECT_TIMEOUT"]
    assert env["PGOPTIONS"] == "-c search_path=x", "an upgrade's statements stay unbounded"
    read = up.alembic_env("postgresql://u:p@h/x", read_only=True, base=base)
    assert read["PGOPTIONS"] == f"-c search_path=x {up.CHECK_PGOPTIONS}"
    assert up.alembic_env("u", read_only=True, base={})["PGOPTIONS"] == up.CHECK_PGOPTIONS
    assert base == {"PATH": "p", "PGOPTIONS": "-c search_path=x"}, "the base is not changed"


def test_failure_names_the_step_and_whether_it_hung():
    assert up.failure("heads", ["boom"], 1) == "alembic heads exited 1"
    hung = up.failure("current", ["ran past 50s"], up.TIMED_OUT)
    assert hung.startswith("alembic current ran past 50s -- ")
    assert "alembic_version" in hung
    assert up.failure("current", [], up.TIMED_OUT).startswith("alembic current ran past its bound")


def test_check_runs_each_call_bounded_and_read_only(db):
    up.check("postgresql://u:p@h/x")
    assert db["bounds"] == [(up.CHECK_STEP_TIMEOUT, True)] * 2


def test_upgrade_keeps_the_long_bound_and_unbounded_statements(db):
    up.upgrade("postgresql://u:p@h/x")
    assert db["bounds"] == [(up.ALEMBIC_TIMEOUT, False)]


def test_a_check_that_hangs_names_its_step_last_on_stderr_and_writes_the_artifact(db, capsys):
    db["answers"][("current",)] = (["ran past 50s"], up.TIMED_OUT)
    assert up.main(["--check"]) == up.FAILED
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("error: alembic current ran past 50s -- ")
    assert "ran past 50s" in up.ARTIFACT.read_text(encoding="utf-8")
    assert db["ran"] == [("current",)], "heads is not asked after current hung"


def test_write_artifact_heads_a_failure_and_empties_on_success(db):
    up.write_artifact(["alembic heads exited 1", "", "boom"])
    assert up.ARTIFACT.read_text(encoding="utf-8") == (
        "# source: scripts/db-upgrade.py\nalembic heads exited 1\n\nboom"
    )
    up.write_artifact([])
    assert up.ARTIFACT.read_text(encoding="utf-8") == ""


def test_fail_records_the_cause_and_names_the_artifact(db, capsys):
    assert up.fail("alembic heads exited 1", ["boom"]) == up.FAILED
    assert "boom" in up.ARTIFACT.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert err.startswith("error: alembic heads exited 1")
    assert str(Path("artifacts", "tasks", "db-upgrade.log")) in err


def test_check_reads_heads_after_current_and_applies_nothing(db):
    assert up.check("postgresql://u:p@h/x") == up.BEHIND
    db["answers"][("current",)] = (["f7b8c9d0e1f2 (head)"], 0)
    assert up.check("postgresql://u:p@h/x") == up.CURRENT
    assert db["ran"] == [("current",), ("heads",)] * 2


def test_check_fails_when_alembic_heads_cannot_answer(db):
    db["answers"][("heads",)] = (["no script_location"], 1)
    assert up.check("postgresql://u:p@h/x") == up.FAILED
    assert "alembic heads exited 1" in up.ARTIFACT.read_text(encoding="utf-8")


def test_upgrade_applies_head(db, capsys):
    assert up.upgrade("postgresql://u:p@h/x") == 0
    assert db["ran"] == [("upgrade", "head")]
    assert capsys.readouterr().out.strip().endswith("upgraded to head")


def test_check_reports_behind_and_applies_nothing(db):
    assert up.main(["--check"]) == up.BEHIND
    assert db["ran"] == [("current",), ("heads",)]


def test_check_reports_current(db):
    db["answers"][("current",)] = (["f7b8c9d0e1f2 (head)"], 0)
    assert up.main(["--check"]) == up.CURRENT


def test_a_database_that_is_not_up_is_unknown_not_a_failure(db):
    """The pass reads 2 as "nothing to do until `db` starts"."""
    db["up"] = up.ABSENT
    assert up.main(["--check"]) == up.UNKNOWN
    assert up.main([]) == up.UNKNOWN
    assert db["ran"] == []


def test_a_port_that_accepts_but_no_postgres_answers_is_unknown_not_a_failure(db, capsys):
    """The 2026-11-12 shape: a dead Docker forward, which the pass filed as a failure."""
    db["up"] = up.SILENT
    assert up.main(["--check"]) == up.UNKNOWN
    assert db["ran"] == []
    assert "docker compose restart db" in capsys.readouterr().out


def test_a_check_alembic_could_not_answer_is_a_failure_with_its_artifact(db, capsys):
    db["answers"][("current",)] = (["Can't locate revision identified by 'zzz'"], 1)
    assert up.main(["--check"]) == up.FAILED
    assert "Can't locate revision" in up.ARTIFACT.read_text(encoding="utf-8")
    assert capsys.readouterr().err.startswith("error: alembic current exited 1")


def test_upgrade_applies_head_and_empties_the_artifact(db):
    up.ARTIFACT.parent.mkdir(parents=True)
    up.ARTIFACT.write_text("stale", encoding="utf-8")
    assert up.main([]) == 0
    assert db["ran"] == [("upgrade", "head")]
    assert up.ARTIFACT.read_text(encoding="utf-8") == ""


def test_a_failed_upgrade_says_so_last_on_stderr(db, capsys):
    """The pass files the last line on stderr as the cause."""
    db["answers"][("upgrade", "head")] = (["DuplicateTable: relation exists"], 1)
    assert up.main([]) == up.FAILED
    assert (
        capsys.readouterr()
        .err.strip()
        .splitlines()[-1]
        .startswith("error: alembic upgrade head exited 1")
    )

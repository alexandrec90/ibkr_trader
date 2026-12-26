"""`ibkr_trader.db.migrate`: what `serve --migrate` runs in the deployed container."""

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from ibkr_trader.db import migrate

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_the_project_root_is_the_checkout_holding_the_migrations():
    """The image lays out `/app/src/ibkr_trader` and `/app/migrations` as the checkout does,
    so resolving from the module finds the chain in both."""
    assert migrate.PROJECT_ROOT == REPO_ROOT


def test_the_config_names_the_real_chain_by_absolute_path():
    """A relative `script_location` only works from the right working directory."""
    config = migrate.alembic_config()
    location = Path(config.get_main_option("script_location"))

    assert location.is_absolute()
    assert location == REPO_ROOT / "migrations"
    assert ScriptDirectory.from_config(config).get_current_head()


def test_the_config_has_no_file_so_env_py_leaves_logging_alone():
    """`migrations/env.py` runs `fileConfig` when the config has a file, and that disables
    every logger already created -- inside `serve`, the scheduler's job log."""
    assert migrate.alembic_config().config_file_name is None


def test_a_root_without_migrations_is_refused_by_name(tmp_path):
    with pytest.raises(FileNotFoundError, match="no alembic migrations"):
        migrate.alembic_config(tmp_path)


def test_upgrade_head_updates_the_extension_then_upgrades_the_chain_to_head(monkeypatch):
    seen = []

    def fake_upgrade(config, revision):
        seen.append((config.get_main_option("script_location"), revision))

    monkeypatch.setattr(migrate.command, "upgrade", fake_upgrade)
    monkeypatch.setattr(migrate, "update_timescaledb", seen.append)

    migrate.upgrade_head()

    assert seen == [
        migrate.get_settings().database_url,
        (str(REPO_ROOT / "migrations"), "head"),
    ]


class FakeServer:
    """Stands in for `psycopg.connect`, recording the statements each connection ran."""

    def __init__(self, behind):
        self.behind = behind
        self.sessions = []

    def connect(self, dsn, autocommit=False):
        self.sessions.append((dsn, autocommit, []))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def execute(self, statement):
        self.sessions[-1][2].append(statement)
        return self

    def fetchone(self):
        return self.behind


def test_an_extension_behind_its_image_is_updated_in_a_session_of_its_own(monkeypatch):
    """TimescaleDB refuses the update once the session has loaded the old library, so the
    `ALTER` must be the first statement on its connection."""
    server = FakeServer(("2.17.2", "2.32.3"))
    monkeypatch.setattr(migrate.psycopg, "connect", server.connect)

    assert migrate.update_timescaledb("postgresql+psycopg://u:p@db:5432/x") is True

    check, update = server.sessions
    assert "pg_available_extensions" in check[2][0]
    assert update == ("postgresql://u:p@db:5432/x", True, ["ALTER EXTENSION timescaledb UPDATE"])


def test_an_extension_that_is_current_or_absent_is_left_alone(monkeypatch):
    server = FakeServer(None)
    monkeypatch.setattr(migrate.psycopg, "connect", server.connect)

    assert migrate.update_timescaledb("postgresql+psycopg://u:p@db:5432/x") is False
    assert len(server.sessions) == 1


def test_a_database_that_is_not_postgres_is_never_connected_to(monkeypatch):
    server = FakeServer(("2.17.2", "2.32.3"))
    monkeypatch.setattr(migrate.psycopg, "connect", server.connect)

    assert migrate.update_timescaledb("sqlite://") is False
    assert server.sessions == []

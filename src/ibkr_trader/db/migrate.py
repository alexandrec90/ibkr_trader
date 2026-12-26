"""Bring the database to the newest migration -- what ``ibkr-trader serve --migrate`` runs first.

The deployed ``app`` container is rebuilt onto merged code by ``docker compose up -d --build``,
and that path ran no ``alembic upgrade head``: a merged migration never reached the database,
and the scheduler ran models ahead of their schema. So the container migrates itself on start.

The config is built in code rather than read from ``alembic.ini`` for two reasons:

- ``script_location = migrations`` in the ini is relative to the *working directory*, so the
  same command finds the chain in the image's ``/app`` and in a checkout only by accident.
  Resolving it from this file holds in both: the project is installed editable, so this module
  sits at ``<root>/src/ibkr_trader/db/`` either way.
- ``migrations/env.py`` calls ``logging.config.fileConfig`` whenever the config has a file,
  and ``fileConfig`` disables every logger that already exists. Run inside ``serve``, after
  the scheduler module is imported, that would silence its job log. With no file it is skipped.
"""

import logging
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from ibkr_trader.config import get_settings

logger = logging.getLogger(__name__)

#: The checkout, or the image's ``/app``: ``src/ibkr_trader/db/migrate.py`` is three below it.
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def alembic_config(root: Path = PROJECT_ROOT) -> Config:
    """An alembic ``Config`` naming ``root``'s migration chain by absolute path."""
    migrations = root / "migrations"
    if not (migrations / "env.py").is_file():
        raise FileNotFoundError(
            f"no alembic migrations at {migrations}; the image must COPY migrations/ beside src/"
        )
    config = Config()
    config.set_main_option("script_location", str(migrations))
    return config


def update_timescaledb(url: str) -> bool:
    """Move an installed TimescaleDB extension to the version the server's image ships.

    A newer ``db`` image opens the volume with the extension still at its old version, on the
    old library the image also carries. Reads and writes work, but the compression policy does
    not: 2.17.2 under 2.32.3's Postgres 16.16 failed every run with ``cannot drop portal ""``,
    which nothing here reports. Returns whether it updated anything.

    Two connections, the second opened by psycopg itself, because TimescaleDB refuses the
    update in a session that has already loaded the old library, which any earlier query does.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        return False
    dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn) as connection:
        behind = connection.execute(
            "SELECT installed_version, default_version FROM pg_available_extensions "
            "WHERE name = 'timescaledb' AND installed_version <> default_version"
        ).fetchone()
    if behind is None:
        return False
    logger.info("migrate: updating the timescaledb extension from %s to %s", *behind)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("ALTER EXTENSION timescaledb UPDATE")
    return True


def upgrade_head(root: Path = PROJECT_ROOT) -> None:
    """The extension to its image's version, then ``alembic upgrade head``, both against the
    configured ``DATABASE_URL``."""
    update_timescaledb(get_settings().database_url)
    command.upgrade(alembic_config(root), "head")

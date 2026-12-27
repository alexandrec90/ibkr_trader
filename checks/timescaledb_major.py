"""Acceptance check for the timescale/timescaledb 2-pg16 -> 2-pg18 move: the collector's
database runs the new major, lost nothing, and the app writes to it.

Reads the running `db` and `app` containers. Prints `name = value` lines:

- `running_major`: the PostgreSQL major the `db` container answers with.
- `<table>`: rows of each table nothing deletes from, counted. Not PostgreSQL's estimate,
  which was 4% below the truth on `social_posts` on 2026-12-27. `daily_price_bars` leaves
  the intraday bars out, because the archive moves those to object storage.
- `app_running`: 1 while the app container runs and can say what its jobs did.
- `app_silent_hours`: how long it has gone without a job writing a row. Counted from its
  last start at the earliest, so a PC that was off is not an app that is stuck.

A migration in progress has both containers down, so it is waited out first
(`scripts/db-major.py` works in the two containers named in `MIGRATING`).

Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

DB = "ibkr_trader-db-1"
APP = "ibkr_trader-app-1"
MIGRATING = ("ibkr-db-major-old", "ibkr-db-major-new")
WAIT_TRIES, WAIT_S = 50, 30.0

QUERIES = {
    "running_major": "SELECT current_setting('server_version_num')::int / 10000",
    "social_posts": "SELECT count(*) FROM social_posts",
    "daily_price_bars": "SELECT count(*) FROM price_bars WHERE bar_size = '1 day'",
    "news_articles": "SELECT count(*) FROM news_articles",
    "sec_facts": "SELECT count(*) FROM sec_facts",
    "predictions": "SELECT count(*) FROM predictions",
    "macro_observations": "SELECT count(*) FROM macro_observations",
    "orders": "SELECT count(*) FROM orders",
}

Run = Callable[[Sequence[str]], str]


def docker(argv: Sequence[str]) -> str:
    """What `docker <argv>` prints, "" when it fails: every measure then reads as short."""
    done = subprocess.run(  # noqa: S603 - fixed argv, no input
        ["docker", *argv],  # noqa: S607 - docker on PATH
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=300,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def query(run: Run, statement: str) -> int:
    """One number from the database, 0 when it does not answer."""
    login = 'psql -X -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"'
    said = run(["exec", DB, "sh", "-c", login, "sh", statement])
    return int(said) if said.isdigit() else 0


def silent_hours(health: Mapping[str, Any], started: dt.datetime, now: dt.datetime) -> float:
    """Hours since any job wrote a row, or since the app started where that is later."""
    wrote = [
        dt.datetime.fromisoformat(job["last_wrote"])
        for job in health["jobs"].values()
        if job.get("last_wrote")
    ]
    return round(max((now - max([started, *wrote])).total_seconds(), 0) / 3600, 2)


def app_rows(run: Run, now: dt.datetime) -> list[str]:
    state = run(["inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}", APP])
    running, _, started = state.partition(" ")
    if running != "true":
        return ["app_running = 0"]
    try:
        health = json.loads(run(["exec", APP, "ibkr-trader", "health", "--json"]))
        hours = silent_hours(health, dt.datetime.fromisoformat(started), now)
    except (KeyError, ValueError):
        return ["app_running = 0"]
    return ["app_running = 1", f"app_silent_hours = {hours}"]


def wait_for_migration(run: Run, sleep: Callable[[float], None] = time.sleep) -> None:
    names = [word for name in MIGRATING for word in ("--filter", f"name=^{name}$")]
    for _ in range(WAIT_TRIES):
        if not run(["ps", "-q", *names]):
            return
        sleep(WAIT_S)


def main(run: Run = docker) -> int:
    wait_for_migration(run)
    for name, statement in QUERIES.items():
        print(f"{name} = {query(run, statement)}")
    for row in app_rows(run, dt.datetime.now(dt.UTC)):
        print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())

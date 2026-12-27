"""Acceptance check for #266: the IB Gateway logs in afresh every Sunday, so Monday's
nightly restart keeps the API up.

Reads the running `ib-gateway` container's own log (`docker logs --timestamps`, so every
line carries a UTC time whatever clock IBC printed in) and probes the API from the `app`
container with `ibkr-trader ibkr-check`. Prints `name = value` lines:

- `mondays_up_after_a_cold_sunday`: the case, whole. A Sunday with a fresh login (below),
  then that night's automatic restart, then a login before the US open on Monday, then an
  API client served on that Monday.
- `sunday_fresh_logins`: Sundays on which IBC logged `Login has completed` after IBKR's
  ~01:00 ET token void -- the weekly full logon `TWS_COLD_RESTART` promises. Printed to
  read a wait by; the case above cannot count without one.
- `stuck_logged_out`: login dialogs that opened `LOGGED_OUT` and were followed by neither
  a login attempt nor a completed login within ten minutes -- the 2026-12-21 symptom.
- `api_connected`: 1 when `ibkr-check` reaches the gateway (retried, so a restart minute
  does not read as an outage), else 0.

Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator

GATEWAY = "ibkr_trader-ib-gateway-1"
APP = "ibkr_trader-app-1"
STUCK_AFTER = dt.timedelta(minutes=10)
# IBKR voids the auto-restart token around 01:00 ET on Sunday; a login after that is fresh.
TOKEN_VOID_HOUR = 1
# The automatic restart is at 23:59 ET (`AutoRestartTime`), and may take past midnight.
NIGHT = dt.time(23)
US_OPEN = dt.time(9, 30)
RESTARTING = ("Restart in progress", "IBC will restart shortly")
# What the gateway prints as an API client leaves it, so one was served.
CLIENT_SERVED = "remove Client"

Event = tuple[dt.datetime, str]


def _nth_sunday(year: int, month: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    first_sunday = first + dt.timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + dt.timedelta(weeks=n - 1)


def to_eastern(utc: dt.datetime) -> dt.datetime:
    """US Eastern wall time (America/Montreal follows it) for a naive UTC time."""
    year = utc.year
    dst_start = dt.datetime.combine(_nth_sunday(year, 3, 2), dt.time(7))  # 02:00 EST
    dst_end = dt.datetime.combine(_nth_sunday(year, 11, 1), dt.time(6))  # 02:00 EDT
    offset = 4 if dst_start <= utc < dst_end else 5
    return utc - dt.timedelta(hours=offset)


def parse(lines: Iterable[str]) -> Iterator[tuple[dt.datetime, str]]:
    """(UTC time, text) for each `docker logs --timestamps` line that carries one."""
    for raw in lines:
        stamp, _, text = raw.rstrip("\n").partition(" ")
        try:
            when = dt.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
        yield when, text


def logged_in(text: str) -> bool:
    """Whether IBC says a login completed. It also logs `Login has completed: exiting via
    [File, Close] menu` as a cold restart begins, which is a logout."""
    return text.rstrip().endswith("Login has completed")


def fresh_sundays(events: list[Event]) -> list[dt.date]:
    """The Sundays the gateway logged in on after IBKR voided the week's token, and before
    that night's own restart, whose login is the one the fresh one is for."""
    days = set()
    for when, text in events:
        local = to_eastern(when)
        fresh = dt.time(TOKEN_VOID_HOUR) <= local.time() < NIGHT
        if logged_in(text) and local.weekday() == 6 and fresh:
            days.add(local.date())
    return sorted(days)


def up_on_monday(events: list[Event], sunday: dt.date) -> bool:
    """Whether the restart of the night after `sunday` logged in before Monday's US open,
    and the gateway then served an API client that Monday."""
    monday = sunday + dt.timedelta(days=1)
    night = dt.datetime.combine(sunday, NIGHT)
    opens = dt.datetime.combine(monday, US_OPEN)
    local = [(to_eastern(when), text) for when, text in events]
    restarted = [
        at for at, text in local if night <= at < opens and any(said in text for said in RESTARTING)
    ]
    if not restarted:
        return False
    logins = [at for at, text in local if restarted[0] <= at < opens and logged_in(text)]
    return bool(logins) and any(
        CLIENT_SERVED in text and at >= logins[0] and at.date() == monday for at, text in local
    )


def stuck_logged_out(events: list[Event], now: dt.datetime) -> int:
    stuck = 0
    for i, (when, text) in enumerate(events):
        if "LoginState is LOGGED_OUT" not in text or now - when < STUCK_AFTER:
            continue
        followed = any(
            ("Login attempt" in later or "Login has completed" in later)
            for at, later in events[i + 1 :]
            if at - when <= STUCK_AFTER
        )
        stuck += not followed
    return stuck


def report(lines: Iterable[str], now: dt.datetime, connected: bool) -> list[str]:
    events = list(parse(lines))
    sundays = fresh_sundays(events)
    return [
        f"mondays_up_after_a_cold_sunday = {sum(up_on_monday(events, day) for day in sundays)}",
        f"sunday_fresh_logins = {len(sundays)}",
        f"stuck_logged_out = {stuck_logged_out(events, now)}",
        f"api_connected = {int(connected)}",
    ]


def probe(tries: int = 3, wait_s: float = 120) -> bool:
    for attempt in range(tries):
        done = subprocess.run(  # noqa: S603 - fixed argv, no input
            ["docker", "exec", APP, "ibkr-trader", "ibkr-check"],  # noqa: S607 - docker on PATH
            capture_output=True,
            check=False,
            timeout=300,
        )
        if done.returncode == 0:
            return True
        if attempt + 1 < tries:
            time.sleep(wait_s)
    return False


def main(argv: list[str]) -> int:
    if argv:  # a saved log, for reading one by hand
        with open(argv[0], encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    else:
        logs = subprocess.run(  # noqa: S603 - fixed argv, no input
            ["docker", "logs", "--timestamps", GATEWAY],  # noqa: S607 - docker on PATH
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        lines = (logs.stdout + logs.stderr).splitlines()
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    for row in report(lines, now, probe()):
        print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

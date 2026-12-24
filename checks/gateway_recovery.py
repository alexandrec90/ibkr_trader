"""Acceptance check for #277: a gateway stopped while `app` runs comes back by itself.

Robo QA stopped `ib-gateway` with `docker stop` at QA_STOP while `app` ran, and the PC went
off the network before the outcome could be read. `restart: unless-stopped` never undoes a
`docker stop`, so the gateway runs again only once something starts it: the collectors job,
after the `paper` job has failed to connect, or a person. Prints `name = value` lines:

- `gateway_recovered`: 1 when the gateway came back during a run of the collectors job. A
  start at any other moment is somebody's, and shows nothing.
- `gateway_overdue`: 1 when it was down for longer than LIMIT_MINUTES (the wait after which
  the collectors job files a failure) while the PC was on and `paper` was due to connect,
  even if it has come back since; or is down with `paper` failing for that long.

When it came back is the first line its log has after the stop, which a later restart of
the PC leaves alone. When the collectors job ran is devkit's own record of its runs.

Stdlib only: it runs on the machine's Python, sent over stdin, so it has no `__file__`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

QA_STOP = datetime(2026, 12, 24, 19, 10, 6, tzinfo=UTC)
# The gateway still logs while it shuts down: `docker stop` allows it 10 seconds.
SHUTDOWN = timedelta(minutes=1)
LIMIT_MINUTES = 75
GATEWAY = "ibkr_trader-ib-gateway-1"
APP = "ibkr_trader-app-1"
ARTIFACT = "/app/logs/scheduler-health.json"
RUNS = Path.home() / "vs-code" / "devkit" / "logs" / "job-runs.jsonl"
COLLECTORS_JOB = "scheduled-collectors"
# `paper` connects on weekdays from 09:30 to 16:30 in New York (`paper.in_sync_window`). In
# UTC, since the machine's Python may have no time zone data: New York is on EST until March.
PAPER_HOURS = (time(14, 30), time(21, 30))
# The job runs every 15 minutes. A longer silence is a PC that was off, and a container that
# starts with it is not judged for an hour, so what went before does not add up.
PC_OFF = timedelta(minutes=30)
# The gateway's first line can trail the end of the run that started it, or clocks differ.
SLACK = timedelta(seconds=30)

Run = tuple[datetime, datetime]


def _when(stamp: str) -> datetime:
    """A UTC timestamp to the second: docker's has more decimals than Python reads."""
    return datetime.fromisoformat(stamp[:19]).replace(tzinfo=UTC)


def came_back(log: str) -> datetime | None:
    """The first moment `log` (`docker logs --timestamps`) has after the shutdown."""
    stamps = [_when(line) for line in log.splitlines() if line[:4].isdigit() and line[10:11] == "T"]
    return min((stamp for stamp in stamps if stamp > QA_STOP + SHUTDOWN), default=None)


def collectors_runs(record: str) -> list[Run]:
    """When each run of the collectors job since QA_STOP began and ended, in order."""
    rows = [json.loads(line) for line in record.splitlines() if f'"{COLLECTORS_JOB}"' in line]
    runs = [(_when(row["started"]), timedelta(seconds=row["seconds"])) for row in rows]
    return sorted((began, began + took) for began, took in runs if began > QA_STOP)


def by_itself(back: datetime | None, runs: list[Run]) -> bool:
    return back is not None and any(began <= back <= ended + SLACK for began, ended in runs)


def down_minutes(back: datetime | None, runs: list[Run]) -> float:
    """The longest the gateway was down with the PC on and `paper` due, until it came back."""
    longest = timedelta()
    first = last_end = None
    for began, ended in runs:
        if back is not None and began > back:
            break
        if began.weekday() >= 5 or not PAPER_HOURS[0] <= began.time() < PAPER_HOURS[1]:
            continue
        if first is None or last_end is None or began - last_end > PC_OFF:
            first = began
        last_end = ended
        longest = max(longest, began - first)
    return longest.total_seconds() / 60


def failing_minutes(paper: dict) -> float:
    """How long `paper` has failed in a row, at least: the intervals between its failures.

    Counted in runs, not by the clock, so a night or a holiday between two is not counted.
    """
    return max(paper["consecutive_failures"] - 1, 0) * paper["interval_seconds"] / 60


def overdue(back: datetime | None, runs: list[Run], paper: dict) -> bool:
    still_failing = back is None and failing_minutes(paper) > LIMIT_MINUTES
    return still_failing or down_minutes(back, runs) > LIMIT_MINUTES


def _docker(*argv: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed read-only docker commands
        ["docker", *argv],  # noqa: S607 - docker is on PATH wherever this stack runs
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # `docker logs` keeps the container's own two streams apart
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    if done.returncode:
        raise SystemExit(f"docker {' '.join(argv)}: exit {done.returncode}\n{done.stdout[-2000:]}")
    return done.stdout


def main() -> int:
    since = QA_STOP.strftime("%Y-%m-%dT%H:%M:%SZ")
    back = came_back(_docker("logs", "--timestamps", "--since", since, GATEWAY))
    paper = json.loads(_docker("exec", APP, "cat", ARTIFACT))["jobs"]["paper"]
    runs = collectors_runs(RUNS.read_text(encoding="utf-8"))
    print(f"gateway: back at {back}, down {down_minutes(back, runs):.0f} min while paper was due")
    print(f"paper: {paper['consecutive_failures']} failures in a row, last run {paper['last_run']}")
    print(f"collectors job: {len(runs)} runs since the stop")
    print(f"gateway_recovered = {int(by_itself(back, runs))}")
    print(f"gateway_overdue = {int(overdue(back, runs, paper))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

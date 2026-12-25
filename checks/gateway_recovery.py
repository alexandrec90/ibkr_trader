"""Acceptance check for #277: a gateway stopped while `app` runs comes back by itself.

`restart: unless-stopped` never undoes a `docker stop`, so a stopped `ib-gateway` runs again
only once something starts it: the collectors job, after the `paper` job has failed to
connect, or a person. This reads every outage from the stop robo QA made at QA_STOP on, each
from the stop to the login after it, and prints `name = value` lines:

- `gateway_recovered`: the outages that ended by themselves and in time. The start was made
  during a run of the collectors job, not by a person nor by Docker as the PC booted; the
  gateway then logged in, and answered `app` over the API, as the `paper` job needs.
- `gateway_overdue`: 1 when, since the last of those, the gateway was without a login for
  longer than LIMIT_MINUTES (the wait after which the collectors job files a failure) while
  the PC was on and `paper` was due to connect, even if it has come back since; or when it
  is not usable now and `paper` has failed for that long.

Docker's engine restarts daily, which stops the gateway cleanly and boots it again. So an
outage may be read only once the gateway has been stopped since: whether it answered then is
read from `app`'s own log, and only the newest outage is asked live.

The evidence does not last: devkit trims its record of the collectors job's runs to about a
day and a half, and a recreated container starts an empty log. So what was read is kept in
KEPT, on the PC the stack runs on, and each measurement adds to it.

Stdlib only: it runs on the machine's Python, sent over stdin, so it has no `__file__`.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

QA_STOP = datetime(2026, 12, 24, 19, 10, 6, tzinfo=UTC)
LIMIT_MINUTES = 75
GATEWAY = "ibkr_trader-ib-gateway-1"
APP = "ibkr_trader-app-1"
DB = "ibkr_trader-db-1"
ARTIFACT = "/app/logs/scheduler-health.json"
RUNS = Path.home() / "vs-code" / "devkit" / "logs" / "job-runs.jsonl"
KEPT = Path.home() / "vs-code" / "ibkr_trader" / "logs" / "gateway-recovery.json"
COLLECTORS_JOB = "scheduled-collectors"
STOP, START, LOGIN = "stop", "start", "login"
# What the gateway's log says at each: the image's own `run.sh` for two of them, then IBC.
MARKS = {
    "Received SIGINT or SIGTERM": STOP,
    "Starting IBC/IB gateway": START,
    "Login has completed": LOGIN,
}
# `paper` connects on weekdays from 09:30 to 16:30 in New York (`paper.in_sync_window`). In
# UTC, since the machine's Python may have no time zone data: New York is on EST until March.
PAPER_HOURS = (time(14, 30), time(21, 30))
# The job runs every 15 minutes. A longer silence is a PC that was off, and a container that
# starts with it is not judged for an hour, so what went before does not add up.
PC_OFF = timedelta(minutes=30)
# The gateway's first line can trail the end of the run that started it, or clocks differ.
SLACK = timedelta(seconds=30)
# Docker starts every `unless-stopped` container together as the PC boots, `db` among them.
BOOT = timedelta(minutes=2)
BOOTED = "starting PostgreSQL"
# What `app` logs as a job opens a connection to the gateway, once it is usable, and when a
# job that needed it failed all the same (one logged into the wrong account, say).
CONNECTING = "Connecting to ib-gateway"
CONNECTED = "Synchronization complete"
JOB_FAILED = re.compile(r"scheduled job '(paper|gateway)' failed")
# Which of the two opened it: `gateway` has a client ID of its own (GATEWAY_CHECK_CLIENT_ID).
GATEWAY_CLIENT = "with clientId 99."
# A connection takes at most a minute: each of its steps times out after 15 s.
CONNECT_LIMIT = timedelta(minutes=2)

Run = tuple[datetime, datetime]
Event = tuple[datetime, str]


def _when(stamp: str) -> datetime:
    """A UTC timestamp to the second: docker's has more decimals than Python reads."""
    return datetime.fromisoformat(stamp[:19]).replace(tzinfo=UTC)


def _stamped(log: str) -> list[tuple[datetime, str]]:
    """The lines of `log` (`docker logs --timestamps`) since QA_STOP, each with its time."""
    lines = [
        (_when(line), line)
        for line in log.splitlines()
        if line[:4].isdigit() and line[10:11] == "T"
    ]
    return [(when, line) for when, line in lines if when >= QA_STOP]


def log_events(log: str) -> set[Event]:
    """Each stop, start and login in the gateway's log."""
    return {
        (when, kind) for when, line in _stamped(log) for mark, kind in MARKS.items() if mark in line
    }


def boots(log: str) -> set[datetime]:
    """Each time `db` started, in its own log."""
    return {when for when, line in _stamped(log) if BOOTED in line}


def job_connecting(line: str) -> str:
    """The job that opened the session of this CONNECTING line."""
    return "gateway" if GATEWAY_CLIENT in line else "paper"


def _waiting(current: dict[str, dict], when: datetime) -> dict | None:
    """The session that has waited longest at `when` for its connection to complete."""
    waiting = [
        one
        for one in current.values()
        if one["connected"] is None and one["start"] <= when <= one["start"] + CONNECT_LIMIT
    ]
    return min(waiting, key=lambda one: one["start"], default=None)


def app_sessions(log: str) -> list[dict]:
    """Each session a job of `app` opened with the gateway, in order: its `start`, and when it
    had a usable connection (`connected`), None when it had none or its job then failed.

    The two jobs run side by side, so both can have one open. A completed connection does not
    say whose it is: it goes to the session waiting longest. If that one's job fails, it was
    the other's where the other still waits.
    """
    opened: list[dict] = []
    current: dict[str, dict] = {}
    for when, line in _stamped(log):
        failed = JOB_FAILED.search(line)
        if CONNECTING in line:
            opened.append({"start": when, "connected": None})
            current[job_connecting(line)] = opened[-1]
        elif CONNECTED in line:
            one = _waiting(current, when)
            if one:
                one["connected"] = when
        elif failed and failed[1] in current:
            one = current.pop(failed[1])
            connected, one["connected"] = one["connected"], None
            other = _waiting(current, connected) if connected else None
            if other:
                other["connected"] = connected
    return opened


def connections(log: str) -> list[datetime]:
    """When a job of `app` had a usable connection to the gateway, in `app`'s log."""
    return [one["connected"] for one in app_sessions(log) if one["connected"]]


def outages(events: set[Event]) -> list[dict]:
    """Each stop with the first start and the login that followed it, and the stop `until`
    which that login held: None when there is none.

    A gateway stopped again before it logged in is still in the same outage.
    """
    found: list[dict] = []
    down = None
    for when, kind in sorted(events | {(QA_STOP, STOP)}):
        if kind == STOP:
            if down is None:
                if found:
                    found[-1]["until"] = when
                down = {"stop": when, "login": None, "until": None}
                found.append(down)
            down["start"] = None
        elif down is not None and kind == START:
            down["start"] = down["start"] or when
        elif down is not None and down["start"]:
            down["login"] = when
            down = None
    return found


def collectors_runs(record: str) -> list[Run]:
    """When each run of the collectors job since QA_STOP began and ended, in order."""
    rows = [json.loads(line) for line in record.splitlines() if f'"{COLLECTORS_JOB}"' in line]
    runs = [(_when(row["started"]), timedelta(seconds=row["seconds"])) for row in rows]
    return sorted((began, began + took) for began, took in runs if began > QA_STOP)


def by_itself(start: datetime, runs: list[Run], booted: set[datetime]) -> bool | None:
    """Whether the collectors job made this start; None until a run that could have made it
    is in the record, which has a run only once it is over."""
    if any(began <= start <= ended + SLACK for began, ended in runs):
        return all(abs(start - boot) > BOOT for boot in booted)
    return False if runs and runs[-1][0] > start else None


def answered(outage: dict, connected: list[datetime]) -> bool:
    """Whether `app` had a usable connection between this outage's login and the next stop."""
    login, until = outage["login"], outage["until"]
    if login is None:
        return False
    return any(login <= when and (until is None or when < until) for when in connected)


def down_minutes(stop: datetime, login: datetime | None, runs: list[Run]) -> float:
    """The longest the outage lasted with the PC on and `paper` due to connect."""
    longest = timedelta()
    first = last_end = None
    for began, ended in runs:
        if began <= stop or (login is not None and began > login):
            continue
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


def judge(
    outage: dict,
    before: dict,
    runs: list[Run],
    booted: set[datetime],
    connected: list[datetime],
) -> dict:
    """What is known of `outage`: what `before` had, and what the record shows now."""
    own = before.get("by_itself")
    if own is None and outage["login"]:
        own = by_itself(outage["start"], runs, booted)
    down = down_minutes(outage["stop"], outage["login"], runs)
    return {
        "by_itself": own,
        "usable": before.get("usable", False) or answered(outage, connected),
        "down": max(down, before.get("down", 0)),
    }


def measures(judged: list[dict], paper: dict) -> tuple[int, int]:
    """`gateway_recovered` and `gateway_overdue`, for the outages in order."""
    late = [one["down"] > LIMIT_MINUTES for one in judged]
    good = [
        n
        for n, one in enumerate(judged)
        if one["by_itself"] and one["usable"] and one["down"] <= LIMIT_MINUTES
    ]
    since = good[-1] + 1 if good else 0
    failing = not judged[-1]["usable"] and failing_minutes(paper) > LIMIT_MINUTES
    return len(good), int(failing or any(late[since:]))


def _run(*argv: str) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603 - fixed docker commands that change nothing
        ["docker", *argv],  # noqa: S607 - docker is on PATH wherever this stack runs
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # `docker logs` keeps the container's own two streams apart
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    return done.returncode, done.stdout


def _docker(*argv: str) -> str:
    code, out = _run(*argv)
    if code:
        raise SystemExit(f"docker {' '.join(argv)}: exit {code}\n{out[-2000:]}")
    return out


def _log(container: str) -> str:
    since = QA_STOP.strftime("%Y-%m-%dT%H:%M:%SZ")
    return _docker("logs", "--timestamps", "--since", since, container)


def answers() -> bool:
    """Whether the gateway answers `app` over the API: a read-only connection."""
    return _run("exec", APP, "ibkr-trader", "ibkr-check")[0] == 0


def main() -> int:
    kept = json.loads(KEPT.read_text(encoding="utf-8")) if KEPT.exists() else {}
    events = log_events(_log(GATEWAY))
    events |= {(_when(stamp), kind) for stamp, kind in kept.get("events", [])}
    booted = boots(_log(DB)) | {_when(stamp) for stamp in kept.get("boots", [])}
    booted.add(_when(_docker("inspect", "--format", "{{.State.StartedAt}}", DB)))
    connected = connections(_log(APP))
    paper = json.loads(_docker("exec", APP, "cat", ARTIFACT))["jobs"]["paper"]
    runs = collectors_runs(RUNS.read_text(encoding="utf-8"))

    found = outages(events)
    before = kept.get("judged", {})
    judged = {
        outage["stop"].isoformat(): judge(
            outage, before.get(outage["stop"].isoformat(), {}), runs, booted, connected
        )
        for outage in found
    }
    latest = judged[found[-1]["stop"].isoformat()]
    if found[-1]["login"] and not latest["usable"]:
        latest["usable"] = answers()

    seen = {
        "events": [[when.isoformat(), kind] for when, kind in sorted(events)],
        "boots": [when.isoformat() for when in sorted(booted)],
        "judged": judged,
    }
    KEPT.parent.mkdir(parents=True, exist_ok=True)
    KEPT.write_text(json.dumps(seen, indent=1), encoding="utf-8")

    for outage in found:
        one = judged[outage["stop"].isoformat()]
        print(f"stopped {outage['stop']}, started {outage['start']}, login {outage['login']}")
        print(f"  by itself: {one['by_itself']}, answers the API: {one['usable']}")
        print(f"  down {one['down']:.0f} min while paper was due")
    print(f"paper: {paper['consecutive_failures']} failures in a row, last run {paper['last_run']}")
    recovered, overdue = measures(list(judged.values()), paper)
    print(f"gateway_recovered = {recovered}")
    print(f"gateway_overdue = {overdue}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

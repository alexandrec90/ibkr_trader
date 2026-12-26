"""Acceptance check for #300: a session counts for the gateway that answered it, not the next.

`gateway_answers.py` counts each gateway's sessions. This puts one real pair of sessions, as
`gateway_pairs.py` has the real jobs log it, just before each stop in RESTARTS, one stop at a
time, and prints `name = value` lines:

- `credited_right`: the stops before which both sessions counted for the gateway stopped then.
- `credited_elsewhere`: sessions counted for any other gateway.
- `gateways_misjudged`: `earlier_missed` and `earlier_miscounted`, which have nothing to find.

Its argument is the jobs' log. Stdlib only.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import gateway_answers as answers
import gateway_recovery as recovery

# The stops, starts and logins of 2026-12-24 in the gateway's own log on desktop-b9fc8vp, the
# text after the time cut to what `gateway_recovery.MARKS` reads. Kept here since a recreated
# container starts an empty log. Twice it logged in within 25 s and was stopped again.
RESTARTS = """\
2026-12-24T16:51:20.318112120Z .> Starting IBC/IB gateway
2026-12-24T16:51:35.330829609Z IBC: Login has completed
2026-12-24T18:07:39.425948341Z .> Received SIGINT or SIGTERM.
2026-12-24T18:15:29.004357903Z .> Starting IBC/IB gateway
2026-12-24T18:15:50.257279163Z IBC: Login has completed
2026-12-24T18:16:48.984280045Z .> Received SIGINT or SIGTERM.
2026-12-24T18:18:59.435137333Z .> Starting IBC/IB gateway
2026-12-24T18:19:16.031268326Z IBC: Login has completed
2026-12-24T19:08:49.217551281Z .> Received SIGINT or SIGTERM.
2026-12-24T19:08:57.128266460Z .> Starting IBC/IB gateway
2026-12-24T19:09:14.392945550Z IBC: Login has completed
2026-12-24T19:09:38.042625819Z .> Received SIGINT or SIGTERM.
2026-12-24T19:09:42.365455298Z .> Starting IBC/IB gateway
2026-12-24T19:09:57.265787283Z IBC: Login has completed
2026-12-24T19:10:06.906631900Z .> Received SIGINT or SIGTERM.
"""
# `gateway_recovery.py` reads nothing older than its own QA_STOP, which is after these.
READ_FROM = datetime(2026, 12, 24, 16, 51, tzinfo=UTC)
# How long before the stop the sessions are over.
BEFORE_STOP = timedelta(seconds=2)
PAIR_OVER = "Scheduler has been shut down"


def first_pair(log: str) -> list[str]:
    """The lines of the first two sessions in the jobs' log, in which nothing failed."""
    lines = log.splitlines()
    return lines[: next(n for n, line in enumerate(lines) if PAIR_OVER in line) + 1]


def ending_at(lines: list[str], end: datetime) -> str:
    """`lines`, moved in time so that the last is at `end`."""
    moved = end - answers._exact(lines[-1])
    return "".join(
        f"{(answers._exact(line) + moved).strftime('%Y-%m-%dT%H:%M:%S.%f')}000Z{line[30:]}\n"
        for line in lines
    )


def replayed(pair: list[str]) -> dict[str, int]:
    """The three counts, over every stop in RESTARTS."""
    found = dict.fromkeys(("credited_right", "credited_elsewhere", "gateways_misjudged"), 0)
    for stop, kind in sorted(recovery.log_events(RESTARTS)):
        if kind != recovery.STOP:
            continue
        log = ending_at(pair, stop - BEFORE_STOP)
        own = other = 0
        for one in answers.earlier_gateways(log, RESTARTS):
            if one["until"] == stop:
                own += one["sessions"]
            else:
                other += one["sessions"]
        counted = answers.measures(log, RESTARTS)
        wrong = counted["earlier_missed"] + counted["earlier_miscounted"]
        print(f"before the stop at {stop}: {own} on that gateway, {other} on others, {wrong} wrong")
        found["credited_right"] += own == 2
        found["credited_elsewhere"] += other
        found["gateways_misjudged"] += wrong
    return found


def main(argv: list[str]) -> int:
    recovery.QA_STOP = READ_FROM
    pair = first_pair(Path(argv[0]).read_text(encoding="utf-8", errors="replace"))
    for name, value in replayed(pair).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

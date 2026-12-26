"""Acceptance check for #285: `gateway_recovery.py` reads from `app`'s own log whether the
gateway answered it.

It takes a line of `ib_async`'s for a completed connection. This holds that reading against
one that does not use the line: a session with the gateway that closed after an exchange of
data, in a job that did not fail. An earlier gateway is one that came back from an outage and
was stopped again since, by its own log: it cannot be asked live any more. Prints
`name = value` lines:

- `answered_sessions`: those sessions, on an earlier gateway.
- `answered_missed`: how many of them, on any gateway, `gateway_recovery.app_sessions` did
  not read.
- `unanswered_counted`: how many it read in a session that failed or never closed.
- `earlier_missed`: earlier gateways with such a session whose outage `gateway_recovery.py`,
  measuring for the first time now, does not judge answered.
- `earlier_miscounted`: earlier gateways without one whose outage it judges answered.

The `gateway` and `paper` jobs run side by side, so two sessions can be open at once. A line
that closes one does not name it, but says how long it lasted, so when it began. Two that began
at the same instant are closer than that tells, so a job that fails settles which was its own.

Its arguments are `app`'s log and the gateway's, as `docker logs --timestamps` gives them.
Stdlib only.
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import gateway_recovery as recovery

CLOSED = re.compile(
    r"Disconnecting from ib-gateway.*\breceived in [1-9]\d* messages, "
    r"session time ([\d.]+) ([a-zµ]?)s\."
)
# `ib_async` writes the duration with an SI prefix.
SECONDS = {"µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3}
# What it logs instead for a session that never had a connection.
REFUSED = "API connection failed"
# A job's failure is logged within milliseconds of the end of its session.
FAILS_WITHIN = timedelta(seconds=0.5)


def _exact(line: str) -> datetime:
    """The line's time to the microsecond: docker's has more decimals than Python reads."""
    return datetime.fromisoformat(line[:26]).replace(tzinfo=UTC)


def _settle(failed: dict, ending: tuple[datetime, bool], at: datetime, others: list[dict]) -> None:
    """Correct whose a closing line was, now that the job of `failed` has failed, at `at`.

    `ending` is the last line that ended a session: when, and whether it closed one or said
    the connection was refused. A job fails as its own session ends, so that one was its own.
    """
    when, closed = ending
    if at - when > FAILS_WITHIN or failed["closed"] == closed:
        return
    mistaken = next((one for one in others if one["closed"] == closed), None)
    if mistaken:
        failed["closed"], mistaken["closed"] = closed, not closed


def sessions(log: str) -> list[dict]:
    """Each session a job opened, in order: its `start`, and whether it `closed` after an
    exchange of data, its job `failed`, and it is `open` still, so how it ends is not known."""
    opened: list[dict] = []
    current: dict[str, dict] = {}
    ending = (datetime.min.replace(tzinfo=UTC), False)
    for _, line in recovery._stamped(log):
        closed = CLOSED.search(line)
        failed = recovery.JOB_FAILED.search(line)
        if recovery.CONNECTING in line:
            opened.append({"start": _exact(line), "closed": False, "failed": False})
            current[recovery.job_connecting(line)] = opened[-1]
        elif REFUSED in line:
            ending = (_exact(line), False)
        elif closed:
            ending = (_exact(line), True)
            began = _exact(line) - timedelta(seconds=float(closed[1]) * SECONDS[closed[2]])
            still_open = [one for one in current.values() if not one["closed"]]
            if still_open:
                min(still_open, key=lambda one: abs(one["start"] - began))["closed"] = True
        elif failed and failed[1] in current:
            one = current.pop(failed[1])
            one["failed"] = True
            _settle(one, ending, _exact(line), list(current.values()))
    for one in opened:
        one["open"] = not one["closed"] and any(one is last for last in current.values())
    return opened


def judged(log: str) -> list[tuple[datetime, bool, bool]]:
    """Each session that is over: its start, whether it was answered, and whether
    `gateway_recovery.py` read it as answered. Both list every session, in the same order."""
    return [
        (one["start"], one["closed"] and not one["failed"], read["connected"] is not None)
        for one, read in zip(sessions(log), recovery.app_sessions(log), strict=True)
        if not one["open"]
    ]


def earlier_gateways(log: str, gateway_log: str) -> list[dict]:
    """Each gateway that logged in after an outage and was stopped again since: its `login`,
    when it was stopped (`until`), how many sessions it answered (`sessions`), and whether
    `gateway_recovery.py` judges its outage answered (`seen`) when nothing was kept from an
    earlier measurement, which is what it knows at its first."""
    answered = [start for start, good, _ in judged(log) if good]
    connected = recovery.connections(log)
    return [
        {
            "login": outage["login"],
            "until": outage["until"],
            # A job may have begun to connect just before the login it then met, but not before
            # the stop: until then the gateway before this one answered.
            "sessions": sum(
                max(outage["stop"], outage["login"] - recovery.CONNECT_LIMIT)
                <= start
                < outage["until"]
                for start in answered
            ),
            "seen": recovery.judge(outage, {}, [], set(), connected)["usable"],
        }
        for outage in recovery.outages(recovery.log_events(gateway_log))
        if outage["login"] and outage["until"]
    ]


def measures(log: str, gateway_log: str) -> dict[str, int]:
    pairs = [(answered, seen) for _, answered, seen in judged(log)]
    earlier = earlier_gateways(log, gateway_log)
    return {
        "answered_sessions": sum(one["sessions"] for one in earlier),
        "answered_missed": sum(answered and not seen for answered, seen in pairs),
        "unanswered_counted": sum(seen and not answered for answered, seen in pairs),
        "earlier_missed": sum(one["sessions"] > 0 and not one["seen"] for one in earlier),
        "earlier_miscounted": sum(one["seen"] and not one["sessions"] for one in earlier),
    }


def main(argv: list[str]) -> int:
    log, gateway_log = (Path(arg).read_text(encoding="utf-8", errors="replace") for arg in argv)
    for start, answered, seen in judged(log):
        print(f"session {start}: answered {answered}, read as answered {seen}")
    for one in earlier_gateways(log, gateway_log):
        print(
            f"gateway from {one['login']} to {one['until']}: answered {one['sessions']} "
            f"sessions, judged answered {one['seen']}"
        )
    for name, value in measures(log, gateway_log).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

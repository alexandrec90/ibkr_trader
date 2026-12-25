"""Acceptance check for #285: `gateway_recovery.py` reads from `app`'s own log whether the
gateway answered it.

It takes a line of `ib_async`'s for a completed connection. This holds that reading against
one that does not use the line: a session with the gateway that closed after an exchange of
data, in a job that did not fail. Prints `name = value` lines:

- `answered_sessions`: those sessions, in the log.
- `answered_missed`: how many of them `gateway_recovery.app_sessions` did not read.
- `unanswered_counted`: how many it read in a session that failed or never closed.

The `gateway` and `paper` jobs run side by side, so two sessions can be open at once. A line
that closes one does not name it, but says how long it lasted, so when it began.

Its argument is the log, as `docker logs --timestamps` gives it. Stdlib only.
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


def _exact(line: str) -> datetime:
    """The line's time to the microsecond: docker's has more decimals than Python reads."""
    return datetime.fromisoformat(line[:26]).replace(tzinfo=UTC)


def sessions(log: str) -> list[dict]:
    """Each session a job opened, in order: its `start`, and whether it `closed` after an
    exchange of data, its job `failed`, and it is `open` still, so how it ends is not known."""
    opened: list[dict] = []
    current: dict[str, dict] = {}
    for _, line in recovery._stamped(log):
        closed = CLOSED.search(line)
        failed = recovery.JOB_FAILED.search(line)
        if recovery.CONNECTING in line:
            opened.append({"start": _exact(line), "closed": False, "failed": False})
            current[recovery.job_connecting(line)] = opened[-1]
        elif closed:
            began = _exact(line) - timedelta(seconds=float(closed[1]) * SECONDS[closed[2]])
            still_open = [one for one in current.values() if not one["closed"]]
            if still_open:
                min(still_open, key=lambda one: abs(one["start"] - began))["closed"] = True
        elif failed and failed[1] in current:
            current.pop(failed[1])["failed"] = True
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


def measures(log: str) -> dict[str, int]:
    pairs = [(answered, seen) for _, answered, seen in judged(log)]
    return {
        "answered_sessions": sum(answered for answered, _ in pairs),
        "answered_missed": sum(answered and not seen for answered, seen in pairs),
        "unanswered_counted": sum(seen and not answered for answered, seen in pairs),
    }


def main(argv: list[str]) -> int:
    log = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    for start, answered, seen in judged(log):
        print(f"session {start}: answered {answered}, read as answered {seen}")
    for name, value in measures(log).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Acceptance check for #285: `gateway_recovery.py` reads from `app`'s own log whether the
gateway answered it.

It takes a line of `ib_async`'s for a completed connection. This holds that reading against
one that does not use the line: a session with the gateway that closed after an exchange of
data, in a job that did not fail. Prints `name = value` lines:

- `answered_sessions`: those sessions, in the log.
- `answered_missed`: how many of them `gateway_recovery.connections` did not read.
- `unanswered_counted`: how many it read in a session that failed or never closed.

Its argument is the log, as `docker logs --timestamps` gives it. Stdlib only.
"""

from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

import gateway_recovery as recovery

CLOSED = re.compile(r"Disconnecting from ib-gateway.*\breceived in [1-9]\d* messages")

Session = tuple[datetime, datetime | None, bool]


def sessions(log: str) -> list[Session]:
    """Each session a job opened: its start, the next one's, and whether it was answered.

    The last one is left out while it is still open: how it ends is not known.
    """
    opened: list[dict] = []
    for when, line in recovery._stamped(log):
        if recovery.CONNECTING in line:
            opened.append({"start": when, "closed": False, "failed": False})
        elif opened and CLOSED.search(line):
            opened[-1]["closed"] = True
        elif opened and any(mark in line for mark in recovery.JOB_FAILED):
            opened[-1]["failed"] = True
    found = [
        (one["start"], after["start"] if after else None, one["closed"] and not one["failed"])
        for one, after in zip(opened, [*opened[1:], None], strict=False)
    ]
    still_open = opened and not (opened[-1]["closed"] or opened[-1]["failed"])
    return found[:-1] if still_open else found


def measures(log: str) -> dict[str, int]:
    read = recovery.connections(log)
    found = sessions(log)
    counted = [
        any(start <= when and (end is None or when < end) for when in read)
        for start, end, _ in found
    ]
    pairs = [(answered, seen) for (_, _, answered), seen in zip(found, counted, strict=True)]
    return {
        "answered_sessions": sum(answered for answered, _ in pairs),
        "answered_missed": sum(answered and not seen for answered, seen in pairs),
        "unanswered_counted": sum(seen and not answered for answered, seen in pairs),
    }


def main(argv: list[str]) -> int:
    log = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    for start, _, answered in sessions(log):
        print(f"session {start}: {'answered' if answered else 'not answered'}")
    for name, value in measures(log).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

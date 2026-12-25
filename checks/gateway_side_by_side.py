"""Acceptance check for #288: the probe's and `paper`'s sessions are told apart in `app`'s log.

Both jobs fall due at the same instant every quarter of an hour, so their sessions with the
gateway are open side by side. A line that closes a session says how long it lasted, so two
closing lines alone show that two sessions overlapped, whoever opened them. Prints
`name = value` lines:

- `side_by_side`: the pairs of sessions that were open at once, by their closing lines.
- `closings_lost`: closing lines `gateway_answers.py` gave to no session.
- `sessions_misread`: sessions that it and `gateway_recovery.py` read differently.

Its argument is the log, as `docker logs --timestamps` gives it. Stdlib only.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import gateway_answers as answers
import gateway_recovery as recovery

# A line is stamped a moment after what it reports.
SLACK = timedelta(seconds=1)


def closed_spans(log: str) -> list[tuple[datetime, datetime]]:
    """When each session that closed began and ended, by its closing line, in order. One that
    began before the log's first connection was opened in a part of the log not read."""
    lines = [line for _, line in recovery._stamped(log)]
    first = next((answers._exact(line) for line in lines if recovery.CONNECTING in line), None)
    spans = []
    for line in lines:
        closed = answers.CLOSED.search(line)
        if closed and first is not None:
            end = answers._exact(line)
            lasted = float(closed[1]) * answers.SECONDS[closed[2]]
            spans.append((end - timedelta(seconds=lasted), end))
    return sorted(span for span in spans if first is not None and span[0] >= first - SLACK)


def measures(log: str) -> dict[str, int]:
    spans = closed_spans(log)
    closed = sum(one["closed"] for one in answers.sessions(log))
    return {
        "side_by_side": sum(
            later[0] < span[1] for n, span in enumerate(spans) for later in spans[n + 1 :]
        ),
        "closings_lost": max(len(spans) - closed, 0),
        "sessions_misread": sum(answered != seen for _, answered, seen in answers.judged(log)),
    }


def main(argv: list[str]) -> int:
    log = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    for began, ended in closed_spans(log):
        print(f"closed session: {began} to {ended}")
    for start, answered, seen in answers.judged(log):
        print(f"session {start}: answered {answered}, read as answered {seen}")
    for name, value in measures(log).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

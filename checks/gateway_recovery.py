"""Acceptance check for #277: a gateway stopped while `app` runs comes back by itself.

Robo QA stopped `ib-gateway` with `docker stop` at QA_STOP while `app` ran, and the PC went
off the network before the outcome could be read. `restart: unless-stopped` never undoes a
`docker stop`, so the gateway runs again only once something starts it: the collectors job,
after the `paper` job has failed to connect. Prints `name = value` lines:

- `gateway_recovered`: 1 when the gateway is running and was started after QA_STOP.
- `gateway_overdue`: 1 when it is down and `paper` has been failing for longer than
  LIMIT_MINUTES, the wait after which the collectors job files a failure.

Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import json
import subprocess
import sys

QA_STOP = "2026-12-24T19:10:06"
LIMIT_MINUTES = 75
GATEWAY = "ibkr_trader-ib-gateway-1"
APP = "ibkr_trader-app-1"
ARTIFACT = "/app/logs/scheduler-health.json"


def recovered(gateway: dict) -> bool:
    """`gateway` is a `docker inspect` state; its UTC timestamps compare as text."""
    return gateway["Running"] and gateway["StartedAt"][:19] > QA_STOP


def failing_minutes(paper: dict) -> float:
    """How long `paper` has failed in a row, at least: the intervals between its failures.

    Counted in runs, not by the clock, so a night or a holiday between two is not counted.
    """
    return max(paper["consecutive_failures"] - 1, 0) * paper["interval_seconds"] / 60


def overdue(gateway: dict, paper: dict) -> bool:
    return not gateway["Running"] and failing_minutes(paper) > LIMIT_MINUTES


def _docker(*argv: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed read-only docker commands
        ["docker", *argv],  # noqa: S607 - docker is on PATH wherever this stack runs
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    if done.returncode:
        raise SystemExit(f"docker {' '.join(argv)}: exit {done.returncode}\n{done.stderr[-2000:]}")
    return done.stdout


def main() -> int:
    gateway = json.loads(_docker("inspect", GATEWAY))[0]["State"]
    paper = json.loads(_docker("exec", APP, "cat", ARTIFACT))["jobs"]["paper"]
    print(f"gateway: running={gateway['Running']} started={gateway['StartedAt']}")
    print(f"paper: {paper['consecutive_failures']} failures in a row, last run {paper['last_run']}")
    print(f"gateway_recovered = {int(recovered(gateway))}")
    print(f"gateway_overdue = {int(overdue(gateway, paper))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

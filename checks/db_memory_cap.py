"""Acceptance check: the memory cap the `db` container runs under is the one compose resolves
from the settings of the checkout named on the command line.

Prints `name = value` lines:

- `db_cap_mib`: the running container's cap, 0 when it has none.
- `off_by_mib`: how far that is from the settings. Left out, which fails the check, when
  either side cannot be read.

Compose's answer holds the database password, so nothing of it is printed but the cap.
Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence

DB = "ibkr_trader-db-1"
MIB = 1024**2

Run = Callable[[Sequence[str]], str]


def docker(argv: Sequence[str]) -> str:
    """What `docker <argv>` prints, "" when it fails."""
    done = subprocess.run(  # noqa: S603 - fixed argv, no input
        ["docker", *argv],  # noqa: S607 - docker on PATH
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def rows(run: Run, checkout: str) -> list[str]:
    said = run(["inspect", "-f", "{{.HostConfig.Memory}}", DB])
    if not said.isdigit():
        return []
    cap = int(said)
    found = [f"db_cap_mib = {cap / MIB:g}"]
    resolved = run(["compose", "--project-directory", checkout, "config", "--format", "json", "db"])
    if resolved:
        wanted = int(json.loads(resolved)["services"]["db"].get("mem_limit", 0))
        found.append(f"off_by_mib = {abs(cap - wanted) / MIB:g}")
    return found


def main(argv: Sequence[str], run: Run = docker) -> int:
    for row in rows(run, argv[0]):
        print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

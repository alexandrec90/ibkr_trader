"""Acceptance check: how long the locked psycopg has been behind its releases on PyPI.

Prints, for the `uv.lock` of the checkout named on the command line:

- `psycopg_days_behind`: days since the oldest stable release newer than the locked one came
  out, the worse of `psycopg` and `psycopg-binary`; 0 when both are the newest. Left out,
  which fails the check, when the lock or PyPI cannot be read.

It reads the result, not Dependabot, whose runs end green while they update nothing here.
Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import json
import re
import sys
import time
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

PACKAGES = ("psycopg", "psycopg-binary")
STABLE = re.compile(r"\d+(\.\d+)*")
TRIES = 3

Files = Sequence[Mapping[str, object]]
Releases = Mapping[str, Files]


def pypi(package: str) -> Releases:
    """Every release PyPI lists for `package`, with its files."""
    for left in reversed(range(TRIES)):
        try:
            url = f"https://pypi.org/pypi/{package}/json"
            with urllib.request.urlopen(url, timeout=20) as answer:  # noqa: S310 - fixed https host
                releases: Releases = json.load(answer)["releases"]
                return releases
        except OSError:
            if not left:
                raise
            time.sleep(2)
    raise AssertionError("unreachable: the last try returns or raises")


def key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def days_behind(locked: str, releases: Releases, now: datetime) -> int:
    """Days since the oldest stable, unyanked release newer than `locked`, 0 for none."""
    out = [
        min(datetime.fromisoformat(str(file["upload_time_iso_8601"])) for file in files)
        for version, files in releases.items()
        if STABLE.fullmatch(version)
        and key(version) > key(locked)
        and files
        and not all(file.get("yanked") for file in files)
    ]
    return max(0, (now - min(out)).days) if out else 0


def main(argv: Sequence[str], ask: Callable[[str], Releases] = pypi) -> int:
    lock = tomllib.loads((Path(argv[0]) / "uv.lock").read_text(encoding="utf-8"))
    locked = {entry["name"]: entry.get("version", "") for entry in lock["package"]}
    now = datetime.now(UTC)
    worst = max(days_behind(locked[package], ask(package), now) for package in PACKAGES)
    print(f"psycopg_days_behind = {worst}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

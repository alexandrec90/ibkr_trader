#!/usr/bin/env python3
"""This project's runtime health check, run by devkit every half hour (`runtime_health.py`).

**It keeps the Questrade login alive.** The one refresh token every PC shares expires after
7 days unused. On the PC that holds it, this asks for a session as any other PC would
(`questrade-task.py session`), which logs in again whenever the last session has run out.
It needs no agent and no other PC, unlike `checks/questrade-every-pc.toml`, which waits for
a checker session before it is first measured.

A login Questrade refuses is red: only a new token mends it. Questrade or the network being
away is not, since the next run asks again. The answer holds a credential, so nothing of it
but an error is ever printed. On any other PC there is nothing to watch. Stdlib only.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import socket
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import runtime_errors

#: `Settings.questrade_host`'s default: a test holds the two together.
HOST = "desktop-b9fc8vp"
#: The main checkout, whose `.env` holds the token: this runs from a detached tree.
TASK = Path("vs-code/ibkr_trader/scripts/questrade-task.py")
TIMEOUT = 150
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
#: A refusal that says nothing about the token: Questrade's side, or the network.
AWAY = re.compile(r"cannot reach|HTTP 5\d\d|HTTP 429")


def ask() -> str:
    """The error the login PC gives for a session, or "" when it gives one."""
    try:
        done = subprocess.run(
            [sys.executable, str(Path.home() / TASK), "session"],
            input="\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return f"no answer in {TIMEOUT} seconds"
    try:
        said = json.loads(done.stdout.strip().splitlines()[-1])
        return "" if "session" in said else str(said["error"])
    except (IndexError, ValueError, KeyError, TypeError):
        return f"exit {done.returncode}: {(done.stderr.strip().splitlines() or ['no answer'])[-1]}"


def main() -> int:
    now = dt.datetime.now(dt.UTC)
    if socket.gethostname().lower() != HOST:
        return runtime_errors.report([], now, notes=[f"the Questrade login is on {HOST}"])
    error = ask()
    if not error or AWAY.search(error):
        return runtime_errors.report([], now, notes=[error or "Questrade login renewed or live"])
    at = now.isoformat(timespec="seconds")
    found = runtime_errors.Finding("questrade-login", error[:300], first=at, last=at)
    return runtime_errors.report([found], now)


if __name__ == "__main__":
    sys.exit(main())

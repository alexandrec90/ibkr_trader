"""Acceptance check: every PC that is on can read the real Questrade accounts.

Each PC runs its own checkout's `questrade-task.py check`, as its owner would, and must
list at least one account. Balances are read and never printed: only a count and, for a
PC that failed, its error line. A PC that is off is neither working nor failing.
"""

import re
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PCS = ("alex-pc", "desktop-ml5f3pj", "desktop-900mt6f", "desktop-b9fc8vp")
TASK = "vs-code/ibkr_trader/scripts/questrade-task.py"
SSH = ("ssh", "-n", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15")
TIMEOUT = 150
RETRY_AFTER = 20
FOUND = re.compile(r"^([1-9]\d*) active account\(s\)", re.MULTILINE)
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(argv: list[str]) -> tuple[int, str]:
    """Its output goes to a file, never a pipe: a child that outlives the time limit would
    hold a pipe open, and Windows' ssh hangs on one inside an SSH login."""
    with tempfile.TemporaryFile() as out:
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT,
                check=False,
                creationflags=NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return 1, f"error: no answer in {TIMEOUT} seconds"
        out.seek(0)
        return done.returncode, out.read().decode("utf-8", errors="replace")


def judge(code: int, out: str) -> tuple[str, str]:
    """`working`, `off` or `failing`, and a line that holds no balance."""
    found = FOUND.search(out)
    if code == 0 and found:
        return "working", f"{found[1]} account(s)"
    if code == 255:  # ssh's own failure: the PC did not answer
        return "off", "not reached"
    errors = [line for line in out.splitlines() if line.startswith("error:")]
    return "failing", (errors or [f"exit {code}, no account listed"])[-1][:300]


def ask(pc: str) -> tuple[str, str]:
    here = pc == socket.gethostname().lower()
    argv = [sys.executable, str(Path.home() / TASK)] if here else [*SSH, pc, f"python {TASK}"]
    argv = [*argv, "check"] if here else [*argv[:-1], f"{argv[-1]} check"]
    said = judge(*run(argv))
    if said[0] == "failing":  # once more: Questrade itself may have been briefly away
        time.sleep(RETRY_AFTER)
        said = judge(*run(argv))
    return said


def main() -> int:
    with ThreadPoolExecutor() as pool:
        said = dict(zip(PCS, pool.map(ask, PCS), strict=True))
    for pc, (state, why) in said.items():
        print(f"{pc}: {state}, {why}")
    states = [state for state, _ in said.values()]
    print(f"pcs_working = {states.count('working')}")
    print(f"pcs_failing = {states.count('failing')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Acceptance check for #291: the checks' ssh command brings a container's log back whole.

Three checks read `app`'s log on the PC that runs the stack. Each one's command is taken from
its file as committed and run through the shell, as devkit does. Only the PC, which becomes
this one, and the container, which becomes one that runs here, are changed. Prints
`name = value` lines:

- `commands_read`: commands that brought back that container's log, whole.
- `commands_not_read`: commands that failed or brought back something else.

Both are 0 when no container runs here to be read. Its argument is a folder to write in.
Stdlib only.
"""

from __future__ import annotations

import re
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

STACK_PC = "desktop-b9fc8vp"
APP = "ibkr_trader-app-1"
# This PC may never have logged in to itself: its key is kept in the work folder.
FIRST_LOGIN = 'ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile="{known}" '


def commands(checks: Path) -> dict[str, str]:
    """The command of each check that reads `app`'s log over ssh, by the check's id."""
    found = {}
    for path in sorted(checks.glob("*.toml")):
        for command in tomllib.loads(path.read_text(encoding="utf-8"))["run"]:
            if command.startswith("ssh ") and f"{APP} " in command:
                found[path.stem] = command
    return found


def sent_here(command: str, host: str, container: str, work: Path) -> str:
    """`command` for this PC and `container`, its log written in `work`."""
    login = FIRST_LOGIN.format(known=(work / "known_hosts").as_posix())
    here = command.replace(STACK_PC, host).replace(APP, container).replace("{work}", str(work))
    return login + here.removeprefix("ssh ")


def docker(*args: str) -> list[str]:
    """The lines docker prints on either stream, none when it fails."""
    done = subprocess.run(  # noqa: S603 - fixed arguments, and a name docker itself gave
        ["docker", *args],  # noqa: S607 - docker is wherever the installer put it
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    text = done.stdout.decode("utf-8", errors="replace")
    return text.splitlines() if done.returncode == 0 else []


def direct(container: str, since: str) -> list[str]:
    return docker("logs", "--timestamps", "--since", since, container)


def whole(before: list[str], got: list[str], after: list[str]) -> bool:
    """Whether `got` is the log that was read directly just before and just after it. The
    container may log more meanwhile, and its oldest lines may pass out of the window."""
    kept = set(got)
    still_there = set(after)
    return bool(before) and all(line in kept for line in before if line in still_there)


def main(argv: list[str]) -> int:
    work = Path(argv[0])
    read = {"commands_read": 0, "commands_not_read": 0}
    for name, command in commands(Path(__file__).parent).items():
        since = re.search(r"--since (\S+)", command)
        window = since[1] if since else "100h"
        names = docker("ps", "--format", "{{.Names}}")
        container = next((one for one in names if direct(one, window)), "")
        if not container:
            print(f"{name}: no container runs here to be read")
            continue
        before = direct(container, window)
        line = sent_here(command, socket.gethostname().lower(), container, work)
        done = subprocess.run(line, shell=True, check=False)  # noqa: S602 - the committed command
        log = work / "app.log"
        got = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.exists() else []
        good = done.returncode == 0 and whole(before, got, direct(container, window))
        read["commands_read" if good else "commands_not_read"] += 1
        print(f"{name}: exit {done.returncode}, {len(got)} of {len(before)} lines of {container}")
        if not good:
            print(f"  it brought back: {got[:2]}")
    for name, value in read.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

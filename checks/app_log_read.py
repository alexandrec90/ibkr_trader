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

import ipaddress
import re
import socket
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STACK_PC = "desktop-b9fc8vp"
APP = "ibkr_trader-app-1"
# This PC may never have logged in to itself: its key is kept in the work folder. Its own
# `~/.ssh/config` gives every PC of the fleet a `HostName` address but itself, so this does.
FIRST_LOGIN = (
    'ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile="{known}" -o HostName={address} '
)
# Tailscale's IPv4 range: sshd listens on that address alone.
TAILNET = ipaddress.ip_network("100.64.0.0/10")


def own_address(host: str) -> str:
    """This PC's tailnet address, or `host` itself when it has none.

    Its name resolves to a link-local address first, which refuses ssh. The checks set a
    `ConnectTimeout`, and with one Windows' ssh does not go on to the next address."""
    try:
        found = socket.gethostbyname_ex(host)[2]
    except OSError:
        return host
    return next((one for one in found if ipaddress.ip_address(one) in TAILNET), host)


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
    login = FIRST_LOGIN.format(known=(work / "known_hosts").as_posix(), address=own_address(host))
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


def direct(container: str, command: str) -> list[str]:
    """The container's log over the time `command` asks for, read without ssh."""
    since = re.search(r"--since (\S+)", command)
    return docker("logs", "--timestamps", "--since", since[1] if since else "0", container)


def whole(before: list[str], got: list[str], after: list[str]) -> bool:
    """Whether `got` is the log that was read directly just before and just after it. The
    container may log more meanwhile, and its oldest lines may pass out of the window."""
    kept = set(got)
    still_there = set(after)
    return bool(before) and all(line in kept for line in before if line in still_there)


def reads(command: str, container: str, work: Path) -> tuple[bool, str]:
    """Whether `command` brings back the log of `container` whole, and what it did."""
    work.mkdir(parents=True, exist_ok=True)
    before = direct(container, command)
    line = sent_here(command, socket.gethostname().lower(), container, work)
    done = subprocess.run(line, shell=True, check=False)  # noqa: S602 - the committed command
    log = work / "app.log"
    got = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.exists() else []
    said = f"exit {done.returncode}, {len(got)} lines, {len(before)} without ssh: {got[:1]}"
    return done.returncode == 0 and whole(before, got, direct(container, command)), said


def main(argv: list[str]) -> int:
    found = commands(Path(__file__).parent)
    names = docker("ps", "--format", "{{.Names}}")
    window = next(iter(found.values()), "")
    container = next((name for name in names if direct(name, window)), "")
    good = []
    if container:
        with ThreadPoolExecutor() as pool:
            one = {
                name: pool.submit(reads, command, container, Path(argv[0]) / name)
                for name, command in found.items()
            }
        for name, result in one.items():
            was_read, said = result.result()
            good.append(was_read)
            print(f"{name}, the log of {container}: {said}")
    print(f"commands_read = {good.count(True)}")
    print(f"commands_not_read = {good.count(False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

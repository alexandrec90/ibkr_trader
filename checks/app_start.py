"""Acceptance check for #277: starting `app` starts the IB gateway where paper trading is on.

Finds every command this project gives for starting `app` (the web UI's task catalog, the
runbooks, and the one devkit's collectors job runs), asks compose on this PC what each
would start (`up --dry-run`, which changes nothing), and reads the real containers. Prints
`name = value` lines:

- `start_commands`: the distinct commands found.
- `starts_without_gateway`: how many of them would leave `ib-gateway` out.
- `gateway_left_behind`: 1 when `app` is running, was started after the gateway stopped,
  and the gateway is still down: the 2026-12-24 symptom.

With the argument `switch` it prints `on = 1` where compose reads PAPER_TRADING_ENABLED=true,
else `on = 0`. Stdlib only: it runs on the machine's Python.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = "src/ibkr_trader/web/tasks.py"
# devkit's `collectors.py`, which keeps the stack up.
COLLECTORS_JOB = ("docker", "compose", "up", "-d", "app")
GATEWAY = "ibkr_trader-ib-gateway-1"
APP = "ibkr_trader-app-1"

Argv = tuple[str, ...]


def starts_app(argv: Argv) -> bool:
    return argv[:2] == ("docker", "compose") and "up" in argv and "app" in argv[argv.index("up") :]


def catalog_commands(source: str) -> set[Argv]:
    """The argument lists in the UI's task catalog that start `app`."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Tuple):
            words = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            argv = tuple(word for word in words if isinstance(word, str))
            if len(argv) == len(node.elts) and starts_app(argv):
                found.add(argv)
    return found


def documented_commands(text: str) -> set[Argv]:
    """The `docker compose ... up ... app` lines of a runbook, inline or in a fence."""
    lines = re.findall(r"docker compose [^`\n#]*", text)
    return {argv for line in lines if starts_app(argv := tuple(line.split()))}


def start_commands(root: Path = ROOT) -> set[Argv]:
    found = {COLLECTORS_JOB}
    found |= catalog_commands((root / CATALOG).read_text(encoding="utf-8"))
    for doc in [root / "README.md", root / "CLAUDE.md", *(root / "docs").rglob("*.md")]:
        found |= documented_commands(doc.read_text(encoding="utf-8"))
    return found


def dry_run(argv: Argv) -> Argv:
    at = argv.index("up") + 1
    return (*argv[:at], "--dry-run", *argv[at:])


def left_behind(app: dict, gateway: dict) -> bool:
    """Whether `app` was started after the gateway stopped, leaving it down. Both are
    `docker inspect` states; its UTC timestamps compare as text to the second."""
    return (
        app["Running"]
        and not gateway["Running"]
        and app["StartedAt"][:19] > gateway["FinishedAt"][:19]
    )


def _docker(argv: Argv) -> str:
    done = subprocess.run(  # noqa: S603 - this project's own commands, dry-run
        argv,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if done.returncode:
        raise SystemExit(f"{' '.join(argv)}: exit {done.returncode}\n{done.stderr[-2000:]}")
    return done.stdout + done.stderr


def _state(container: str) -> dict:
    return json.loads(_docker(("docker", "inspect", container)))[0]["State"]


def main(argv: list[str]) -> int:
    if argv == ["switch"]:
        services = _docker(("docker", "compose", "--profile", "paper-true", "config", "--services"))
        print(f"on = {int('ib-gateway' in services.split())}")
        return 0
    commands = sorted(start_commands())
    without = [c for c in commands if GATEWAY not in _docker(dry_run(c))]
    for command in without:
        print(f"leaves the gateway out: {' '.join(command)}")
    print(f"start_commands = {len(commands)}")
    print(f"starts_without_gateway = {len(without)}")
    print(f"gateway_left_behind = {int(left_behind(_state(APP), _state(GATEWAY)))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

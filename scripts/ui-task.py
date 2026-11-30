#!/usr/bin/env python3
"""Open the local UI: build the frontend if it is stale, then serve it until Ctrl+C.

The one-click entrypoint for `ibkr-trader ui`, shaped like `report-task.py` so a
devkit workspace task can dispatch to it. What it adds over the bare command is what a
terminal user does by hand once and a task must do every time:

  - **`npm ci`** when `frontend/node_modules` is missing (a fresh worktree has none), or
    was installed by another Node or from another `package-lock.json`. npm picks
    platform-native optional deps at install time: a tree installed under Node 18 lacked
    rolldown's binding, so the build died under the Node 26 devkit switched to
    (2026-11-27) on every wake. A stamp in `node_modules` after each `npm ci` records the
    Node version and the lockfile's hash; anything unreadable counts as stale.
  - **`npm run build`** when `frontend/dist/index.html` is missing or older than any
    frontend source, so the page served is the code on disk, never a stale bundle.
  - **The `[ui]` extra**, via `uv run --extra ui`, which adds fastapi/uvicorn and leaves
    every other installed extra alone. Without `uv` on PATH it falls back to the venv's
    interpreter, and the CLI's own error names the missing extra.

The server is a foreground process on 127.0.0.1 that ends with its terminal: nothing
stays resident. Under devkit's "IBKR: Open Trader UI" task, **close the terminal** to
stop it. Ctrl+C does not reach it there, because the dispatcher's `log-wrap.py` starts
this script without a console. Closing the terminal does not reach it either; it kills
only `log-wrap.py`. So this script hands its own parent's PID to the server as
`--exit-with-pid`, and the server stops when that process is gone
(`src/ibkr_trader/web/lifetime.py`). Run by hand, that parent is your shell.

  - **The `db` container**, because the UI reads Postgres and a stopped database leaves
    a page of 503s. `up -d --wait` is a no-op when it is already healthy. If it cannot
    start, the server starts anyway, since the static reports need no database, and the
    terminal says why the data pages are down. Only when `DATABASE_URL` names this
    machine: a research PC reads the collector PC's database over the tailnet, and a
    local container there would serve nothing.

    python scripts/ui-task.py [--port N] [--no-open]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND = REPO_ROOT / "frontend"

# What a build reads besides `src/`: a change to any of these makes `dist/` stale.
BUILD_INPUTS = (
    "index.html",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "vite.config.ts",
)

# Written by this script after a successful `npm ci`, which deletes it with the old tree.
INSTALL_STAMP = Path("node_modules") / ".ui-task-install.json"
NPM_CI_ARGS = ("ci", "--no-fund", "--no-audit")


def python_exe(root: Path = REPO_ROOT) -> str:
    """The project venv's interpreter, falling back to the current one."""
    candidate = root / ".venv" / "Scripts" / "python.exe"
    return str(candidate) if candidate.is_file() else sys.executable


def server_prefix(uv: str | None, root: Path = REPO_ROOT) -> list[str]:
    """The prefix that runs Python with the `[ui]` extra installed. Pure."""
    return [uv, "run", "--extra", "ui", "python"] if uv else [python_exe(root)]


def build_inputs(frontend: Path) -> Iterable[Path]:
    yield from (p for p in (frontend / "src").rglob("*") if p.is_file())
    yield from (frontend / name for name in BUILD_INPUTS if (frontend / name).is_file())


def needs_build(frontend: Path) -> bool:
    """True when `dist/index.html` is missing or older than any build input."""
    built = frontend / "dist" / "index.html"
    if not built.is_file():
        return True
    stamp = built.stat().st_mtime
    return any(path.stat().st_mtime > stamp for path in build_inputs(frontend))


def lock_hash(frontend: Path) -> str | None:
    """sha256 of `package-lock.json`, or None when it cannot be read."""
    try:
        return hashlib.sha256((frontend / "package-lock.json").read_bytes()).hexdigest()
    except OSError:
        return None


def install_stamp(frontend: Path, node_version: str | None) -> dict[str, str] | None:
    """What a stamp written now would hold; None when any part of it is unknown."""
    lock = lock_hash(frontend)
    if not node_version or lock is None:
        return None
    return {"node": node_version, "lock_sha256": lock}


def read_stamp(frontend: Path) -> object:
    """The stamp `npm ci` last left, or None when it is missing or unparseable."""
    try:
        return json.loads((frontend / INSTALL_STAMP).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_stamp(frontend: Path, node_version: str | None) -> bool:
    """Record the install `npm ci` just made; False (and no stamp) if a part is unknown."""
    stamp = install_stamp(frontend, node_version)
    if stamp is None:
        return False
    (frontend / INSTALL_STAMP).write_text(json.dumps(stamp), encoding="utf-8")
    return True


def needs_install(frontend: Path, node_version: str | None) -> bool:
    """True unless `node_modules` was installed by `node_version` from this lockfile."""
    if not (frontend / "node_modules").is_dir():
        return True
    current = install_stamp(frontend, node_version)
    return current is None or read_stamp(frontend) != current


def node_for(npm: str) -> str | None:
    """The `node` that `npm` runs under: the one beside it, as Windows' `npm.cmd` picks
    first, else PATH's, as `npm.cmd`'s fallback and POSIX's `#!/usr/bin/env node` do."""
    here = Path(npm).parent
    for name in ("node.exe", "node"):
        if (here / name).is_file():
            return str(here / name)
    return shutil.which("node")


def node_version(npm: str) -> str | None:
    """`node --version` of the node `npm` resolves to; None when it cannot be run."""
    node = node_for(npm)
    if node is None:
        return None
    try:
        out = subprocess.run(
            [node, "--version"], capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def npm_steps(frontend: Path, npm: str, node_version: str | None) -> list[list[str]]:
    """The npm commands to run before serving, in order; empty when `dist/` is current.

    A reinstall always rebuilds too: `dist/` came from the tree it replaced."""
    steps = []
    if needs_install(frontend, node_version):
        steps.append([npm, *NPM_CI_ARGS])
    if steps or needs_build(frontend):
        steps.append([npm, "run", "build"])
    return steps


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def database_url(root: Path = REPO_ROOT, environ: Mapping[str, str] | None = None) -> str:
    """`DATABASE_URL` as `Settings` resolves it: the environment, then `.env`; "" if unset."""
    env = os.environ if environ is None else environ
    if env.get("DATABASE_URL"):
        return env["DATABASE_URL"]
    try:
        lines = (root / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() == "DATABASE_URL":
            return value.strip().strip("\"'")
    return ""


def database_is_local(url: str) -> bool:
    """Whether the UI's database is on this machine. Unset is: `Settings`' default is
    127.0.0.1. A compose service name (`db`) is not: that URL is the container's view."""
    return not url or urlsplit(url).hostname in LOCAL_HOSTS


def start_db(docker: str | None, root: Path = REPO_ROOT) -> bool:
    """Bring up the `db` container and wait for its healthcheck; False if it did not."""
    if docker is None:
        print("[ui] docker is not on PATH; the database pages will be down", flush=True)
        return False
    print("[ui] starting the database", flush=True)
    code = subprocess.run(
        [docker, "compose", "up", "-d", "--wait", "db"], cwd=root, check=False
    ).returncode
    if code:
        print(f"[ui] docker compose exited {code}; the database pages will be down", flush=True)
    return code == 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build (if stale) and serve the local UI.")
    parser.add_argument("--port", type=int, help="loopback port (default: UI_PORT, else 8001)")
    parser.add_argument("--no-open", action="store_true", help="do not open a browser")
    return parser.parse_args(argv)


def serve_argv(prefix: list[str], args: argparse.Namespace, launcher_pid: int) -> list[str]:
    """The `ibkr-trader ui` command line, tied to `launcher_pid`. Pure -- unit-tested."""
    argv = [*prefix, "-m", "ibkr_trader.cli", "ui", "--exit-with-pid", str(launcher_pid)]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.no_open:
        argv.append("--no-open")
    return argv


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    # Read first: once a slow npm build has run, the launcher may already be gone.
    launcher = os.getppid()
    npm = shutil.which("npm")
    node = node_version(npm) if npm else None
    steps = npm_steps(FRONTEND, npm or "npm", node)
    if steps and npm is None:
        print("[ui] npm is not on PATH; install Node 24+ to build frontend/", flush=True)
        return 1
    for step in steps:
        print(f"[ui] {' '.join(step[1:])} in frontend/", flush=True)
        code = subprocess.run(step, cwd=FRONTEND, check=False).returncode
        if code:
            return code
        if tuple(step[1:]) == NPM_CI_ARGS and not write_stamp(FRONTEND, node):
            print(
                "[ui] could not read node's version or package-lock.json; "
                "the next run reinstalls",
                flush=True,
            )
    url = database_url()
    if database_is_local(url):
        start_db(shutil.which("docker"))
    else:
        print(f"[ui] the database is on {urlsplit(url).hostname}; not starting a local one")
    try:
        return subprocess.run(
            serve_argv(server_prefix(shutil.which("uv")), args, launcher),
            cwd=REPO_ROOT,
            check=False,
        ).returncode
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

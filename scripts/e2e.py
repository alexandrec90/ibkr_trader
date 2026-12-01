#!/usr/bin/env python3
"""The end-to-end tiers: the tests the hermetic SQLite suite cannot be.

The contract `.claude/rules/local-e2e.md` states: exit 0 green, anything else red, each
failure printed as a `FAILED <id>` line. With no flag it runs the tests marked `local`,
which need this workstation, as devkit's `devkit-local-e2e` job would. `--ci` runs the
tests marked `ci_e2e` instead, under the same contract: those need a TimescaleDB server
and nothing else, which the `PR Gate` workflow's `E2E` job provides as a service container
on each default-branch commit (`DATABASE_URL` pointing at it). `addopts` deselects both
markers from every other run, so the ordinary suite stays the hermetic one.

No test is `local` today, so `.devkit.toml` says `[delivery] e2e = "ci"` and the nightly
job leaves this project to CI. The flagless run stays for whatever needs this PC next: a
live IB Gateway or a login would be `local`, never `ci_e2e`.

**A skip is a failure under the scheduler** (`DEVKIT_E2E` set): the checkout is the one
the tests were written for, so nothing has a reason left to skip. By hand a skip is listed
and does not fail the run by itself.

**A run that executed nothing is red**, whoever ran it: a green from zero tests is a skip
reported as a pass.

**A fixture error is printed as `FAILED` too.** pytest's own line for one says `ERROR`,
and the failing id is what the fix pass groups by, so a database that stopped answering
would otherwise be signed by an exit code alone.

**It goes through `uv run --frozen --inexact --extra ui`.** The tier drives the UI's
FastAPI app, which the `ui` extra installs, and a checkout's `.venv` need not hold it.
`--inexact` so the run leaves the other extras the checkout's `.venv` holds where they
are; `--frozen` because the pass requires this checkout free of tracked edits, and
`uv run` would otherwise be free to rewrite `uv.lock`.

**It collects only the modules that carry the marker.** A whole-`tests` run imports every
module before `-m` deselects anything, so a module that `importorskip`s an extra the
checkout's `.venv` lacks (`ml`, `report`, `archive`) was reported as a collection skip,
and a skip fails the scheduled run although none of its tests is in the tier.

**It starts the `db` container first** (`docker compose up -d --wait db`, idempotent),
unless `DATABASE_URL` is set: then the caller provides the database, as CI's `E2E` job
does with its service container. A run on an idle PC has nobody to start it: a Docker
reset that left the container gone turned the whole tier red with "nothing accepts
connections on 127.0.0.1:5433". Without docker the tests' own failure names what is missing.

Stdlib only, for `.claude/rules/task-scripts.md`'s reason: the caller may be the machine's
Python, not this project's. The junit report stays in `logs/e2e-junit.xml`.

Usage:
    python scripts/e2e.py                                         # the local tier
    python scripts/e2e.py --ci                                    # the tier CI runs
    python scripts/e2e.py --ci tests/test_e2e_postgres.py::test_x # those alone, in the tier
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT = REPO_ROOT / "logs" / "e2e-junit.xml"

# Spelled as devkit's `e2e-pass.ENV_FLAG` spells it.
ENV_FLAG = "DEVKIT_E2E"
MARKER = "local"
CI_MARKER = "ci_e2e"
CI_FLAG = "--ci"
# The compose service the tier's tests connect to.
DB_SERVICE = "db"
# Set by whoever already provides the database, CI's service container included.
DB_URL_VAR = "DATABASE_URL"
# uv's switch for "run in the environment as it stands".
NO_SYNC = "UV_NO_SYNC"

PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"

# Windows opens a console for a console program a window-less parent starts, so a nightly
# run would put one on the desktop. 0 everywhere else, and absent from `subprocess` there.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class Case:
    """One test from the junit report, named as pytest's summary names it."""

    ident: str
    outcome: str
    message: str = ""


def pytest_id(classname: str, name: str) -> str:
    """`tests.test_x.TestY` + `test_z` as `tests/test_x.py::TestY::test_z`. Pure.

    A collection error has no classname and holds the module as its name, which is
    already the best id there is.
    """
    parts = classname.split(".") if classname else []
    modules = [i for i, part in enumerate(parts) if part.startswith("test_")]
    if not modules:
        return name
    module = modules[0] + 1
    return "::".join(["/".join(parts[:module]) + ".py", *parts[module:], name])


def cases(report: Path) -> list[Case]:
    """Every case in a pytest junit report; unreadable is none, an empty run to `verdict`."""
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError):
        return []
    found = []
    for case in root.iter("testcase"):
        ident = pytest_id(case.get("classname", ""), case.get("name", "?"))
        ended = next((e for e in case if e.tag in ("failure", "error", "skipped")), None)
        if ended is None:
            found.append(Case(ident, PASSED))
        else:
            outcome = SKIPPED if ended.tag == SKIPPED else FAILED
            found.append(Case(ident, outcome, ended.get("message", "")))
    return found


def _first_line(message: str) -> str:
    return message.strip().splitlines()[0] if message.strip() else "no reason given"


def split_args(argv: Sequence[str]) -> tuple[str, list[str]]:
    """`(marker, named ids)`: `--ci` anywhere picks the CI tier, the rest are ids. Pure."""
    named = [arg for arg in argv if arg != CI_FLAG]
    return (CI_MARKER if len(named) < len(argv) else MARKER), named


def verdict(
    code: int, found: Sequence[Case], strict: bool, marker: str = MARKER
) -> tuple[int, list[str]]:
    """`(exit code, lines to print)` for pytest's `code` and the cases it reported. Pure.

    pytest printed its own `FAILED` lines, which `failed` here repeats: its report does
    not say which of them were `ERROR`, and a repeat of an id is the same signature.
    """
    skips = [case for case in found if case.outcome == SKIPPED]
    ran = [case for case in found if case.outcome != SKIPPED]
    lines = [f"FAILED {c.ident} - {_first_line(c.message)}" for c in ran if c.outcome == FAILED]
    word = "FAILED" if strict else "SKIPPED"
    lines += [f"{word} {c.ident} - skipped: {_first_line(c.message)}" for c in skips]
    if not ran:
        lines.append(f"e2e: no {marker} test executed, which is not a pass")
        return (code or 1), lines
    if strict and skips:
        lines.append(f"e2e: {len(skips)} test(s) skipped under the scheduled run")
        return (code or 1), lines
    return code, lines


def tier_modules(root: Path, marker: str = MARKER) -> list[str]:
    """The test modules under `root/tests` that mark a test `marker`, as relative paths.

    A module puts a test in the tier with `pytestmark = pytest.mark.<marker>` or the
    decorator. `["tests"]` when none does, so the run still reports "no test executed".
    """
    text = f"mark.{marker}"
    found = sorted(
        path.relative_to(root).as_posix()
        for path in (root / "tests").rglob("test_*.py")
        if text in path.read_text(encoding="utf-8", errors="replace")
    )
    return found or ["tests"]


def db_argv(docker: str) -> list[str]:
    """The command that starts the tier's database and waits for it to be healthy. Pure."""
    return [docker, "compose", "up", "-d", "--wait", DB_SERVICE]


def start_db(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    docker: str | None,
    root: Path,
) -> list[str]:
    """Start the `db` container; the lines to print about it (none when it came up)."""
    if docker is None:
        return ["e2e: docker is not on PATH; the db container was not started"]
    done = runner(
        db_argv(docker),
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=NO_WINDOW,
    )
    if done.returncode == 0:
        return []
    said = _first_line(f"{done.stderr or ''}\n{done.stdout or ''}")
    return [f"e2e: docker compose exited {done.returncode} starting {DB_SERVICE}: {said}"]


def pytest_argv(report: Path, named: Sequence[str] = (), marker: str = MARKER) -> list[str]:
    """The argv to run. Pure but for `tier_modules`' reads. `-m` comes after `addopts`, so
    it replaces their deselection."""
    return [
        "uv",
        "run",
        "--frozen",
        "--inexact",
        "--extra",
        "ui",
        "python",
        "-m",
        "pytest",
        *(named or tier_modules(REPO_ROOT, marker)),
        "-m",
        marker,
        "--tb=short",
        "-q",
        "-rfE",
        # This tier must not rewrite the last-failed set `run-tests.py --changed` reads.
        "-p",
        "no:cacheprovider",
        f"--junitxml={report}",
    ]


def run_env(env: Mapping[str, str], root: Path) -> dict[str, str]:
    """The environment pytest runs in. Pure but for one `exists`.

    `UV_NO_SYNC` is dropped where `root` has no `.venv`. A session whose tree borrows its
    checkout's `.venv` carries it so `uv run` leaves that venv alone, and it reaches a run
    such a session starts in any other tree: there `uv run` made an empty `.venv` and
    installed nothing into it. A tree that has a `.venv`, borrowed or its own, keeps it.
    """
    out = {**env, "PYTHONUTF8": "1"}
    if not (root / ".venv").exists():
        out.pop(NO_SYNC, None)
    return out


def _printable(text: str) -> str:
    """ASCII, so a by-hand run on a cp1252 console cannot die printing a traceback."""
    return text.encode("ascii", "backslashreplace").decode("ascii")


def main(
    argv: list[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    env: Mapping[str, str] = os.environ,
    docker: str | None = None,
) -> int:
    marker, named = split_args(sys.argv[1:] if argv is None else argv)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.unlink(missing_ok=True)
    if not env.get(DB_URL_VAR):
        found = shutil.which("docker") if docker is None else docker
        for line in start_db(runner, found or None, REPO_ROOT):
            print(_printable(line), flush=True)
    # Captured and re-printed rather than inherited: a window-less child that captures
    # nothing writes to its hidden console, not to the pipe the pass reads.
    done = runner(
        pytest_argv(REPORT, named, marker),
        cwd=REPO_ROOT,
        env=run_env(env, REPO_ROOT),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=NO_WINDOW,
    )
    print(_printable(done.stdout or ""), end="", flush=True)
    print(_printable(done.stderr or ""), end="", file=sys.stderr, flush=True)
    code, lines = verdict(done.returncode, cases(REPORT), bool(env.get(ENV_FLAG)), marker)
    for line in lines:
        print(_printable(line), flush=True)
    print(f"e2e: report in {REPORT.relative_to(REPO_ROOT).as_posix()}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())

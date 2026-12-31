#!/usr/bin/env python3
"""Carry this PC's database onto the PostgreSQL major `docker-compose.yml` pins, with a way back.

A PostgreSQL major cannot open the files of the one before it, so each major has a volume of
its own, and compose refuses to start until this script has filled it (the `db` service's
comments). On the PC that holds the data:

    python scripts/db-major.py migrate
    python scripts/db-major.py init      # a PC with no database yet: an empty volume
    python scripts/db-major.py check     # reads only: exit 1 while a `migrate` is owed here

`migrate`:

1. pulls both images and checks the free space, before anything stops;
2. stops `app` and `db`, and starts the old major alone on the old volume, with no network;
3. records what it holds: every table's rows and a hash of them, the sequences, indexes,
   constraints, hypertables, chunks and policies;
4. dumps it with the new major's `pg_dump` into `--backup-dir`, beside that record;
5. restores the dump into the new volume, in a folder the `db` service does not look at;
6. records the same of the restored copy, and only if the two are equal moves the folder to
   where the service looks, starts `db` from compose, and writes and reads a row there;
7. on any failure removes the new volume it was filling, and starts the old major again on
   the old volume.

The old volume and the backup are never deleted. A PC already carried over, or holding no
old volume, is left as it is. With `--rehearse` it works on the volumes it is given and
touches no compose service, which is how to try it on a copy.

Exit codes: 0 done or nothing to do, 1 failed (and the old version is back), 2 failed and
the old version could NOT be started again, 3 refused because the paper loop may trade.
Every run but `check` writes `logs/db-major.json`. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = REPO_ROOT / "logs" / "db-major.json"
ROLLBACK_FILE = REPO_ROOT / "logs" / "db-major-old.yml"

PROJECT = "ibkr_trader"
OLD_MAJOR, NEW_MAJOR = 16, 18
OLD_VOLUME = "ibkr_trader_pgdata"
NEW_VOLUME = "ibkr_trader_pgdata18"
OLD_MOUNT = "/var/lib/postgresql/data"
NEW_MOUNT = "/var/lib/postgresql"
#: Where the `db` service looks (the image's own PGDATA), and where a copy waits until then.
READY_DIR = f"{NEW_MOUNT}/{NEW_MAJOR}/docker"
FILLING_DIR = f"{NEW_MOUNT}/{NEW_MAJOR}/incoming"
#: On every volume this script creates, so that it never removes one it did not.
LABEL = "ibkr_trader.db-major"
SOURCE, TARGET = "ibkr-db-major-old", "ibkr-db-major-new"

OK, FAILED, STRANDED, REFUSED = 0, 1, 2, 3
QUICK, HEAVY = 300.0, 4 * 3600.0
READY_TRIES = 300
PULL_TRIES, PULL_PAUSE = 4, 30.0
#: The dump, the new volume, and its write-ahead log can all be on the disk checked.
SPACE_FACTOR = 3
GIB = 1024**3
#: Monday to Friday in UTC, wide enough for the US session in either season with an hour
#: before it: this runs on the machine's Python, which has no time zone data on Windows.
TRADING_UTC = ((12, 30), (21, 15))

# A TimescaleDB restore emits these; anything else fails the run. `role ... already exists`:
# initdb made the superuser that the globals then set the password of.
IGNORABLE = (
    re.compile(r'extension "[^"]+" already exists', re.IGNORECASE),
    re.compile(r'role "[^"]+" already exists', re.IGNORECASE),
)

# `t::text` renders the same on both majors once these are fixed. Serial and without
# chunkwise aggregation, for the memory reason docker-compose.yml gives.
SESSION = (
    "SET timezone='UTC'; SET datestyle='ISO, YMD'; SET extra_float_digits=1; "
    "SET bytea_output='hex'; SET max_parallel_workers_per_gather=0; "
    "SET timescaledb.enable_chunkwise_aggregation=off;"
)
TABLES_SQL = (
    "SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace "
    "AND relkind IN ('r','p') ORDER BY 1"
)
# One JSON document of everything but the rows. NOT NULL constraints are left out: they are
# rows of pg_constraint from 18 on only, and `columns` holds them on both.
SCHEMA_SQL = """
SELECT json_build_object(
 'extensions', (SELECT json_object_agg(extname, extversion ORDER BY extname) FROM pg_extension),
 'encoding', (SELECT pg_encoding_to_char(encoding) || ' ' || datcollate || ' ' || datctype
   FROM pg_database WHERE datname = current_database()),
 'columns', (SELECT json_agg(c.relname || '.' || a.attname || ' '
     || format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
     ORDER BY c.relname, a.attname)
   FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
   WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p')
     AND a.attnum > 0 AND NOT a.attisdropped),
 'sequences', (SELECT json_object_agg(sequencename, last_value ORDER BY sequencename)
   FROM pg_sequences WHERE schemaname = 'public'),
 'indexes', (SELECT json_agg(indexdef ORDER BY indexdef)
   FROM pg_indexes WHERE schemaname = 'public'),
 'constraints', (SELECT json_agg(conrelid::regclass || ' ' || conname || ' '
     || pg_get_constraintdef(oid) ORDER BY conrelid::regclass::text, conname)
   FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND contype <> 'n'),
 'hypertables', (SELECT json_agg(hypertable_name || ' ' || num_chunks || ' chunks'
     ORDER BY hypertable_name) FROM timescaledb_information.hypertables),
 'compressed_chunks', (SELECT count(*) FROM timescaledb_information.chunks WHERE is_compressed),
 'policies', (SELECT json_agg(proc_name || ' ' || hypertable_name || ' ' || schedule_interval
     || ' ' || config::text ORDER BY proc_name, hypertable_name)
   FROM timescaledb_information.jobs WHERE hypertable_name IS NOT NULL)
)"""


class MajorError(Exception):
    """A step that did not do what the next one relies on."""


class Refused(MajorError):
    """Not now: nothing was touched."""


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[..., Result]


def run_command(
    argv: Sequence[str],
    timeout: float,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Result:
    """Run `argv` without a shell; a timeout or a missing program is a failed result."""
    try:
        done = subprocess.run(
            list(argv),
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=REPO_ROOT,
            env={**os.environ, **(env or {})},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Result(124, "", f"timed out after {timeout:g}s")
    except OSError as exc:
        return Result(127, "", str(exc))
    return Result(done.returncode, done.stdout or "", done.stderr or "")


@dataclass(frozen=True)
class Plan:
    old_volume: str
    new_volume: str
    old_image: str
    new_image: str
    backup_dir: Path
    user: str
    password: str = field(repr=False)
    database: str = PROJECT
    rehearse: bool = False
    memory: str = "2g"


def images(compose_text: str) -> tuple[str, str]:
    """`(old, new)`: the image compose pins for `db`, and the same release on the old major.
    The same TimescaleDB on both sides, because its catalog only restores onto itself."""
    pinned = rf"^\s*image:\s*(timescale/timescaledb:\S+)-pg{NEW_MAJOR}\s*$"
    found = re.search(pinned, compose_text, re.M)
    if found is None:
        raise MajorError(f"docker-compose.yml pins no timescale/timescaledb image on {NEW_MAJOR}")
    return f"{found[1]}-pg{OLD_MAJOR}", f"{found[1]}-pg{NEW_MAJOR}"


def may_trade(now: datetime) -> bool:
    """Whether the paper loop's market session is on, or starts within the hour."""
    return now.weekday() < 5 and TRADING_UTC[0] <= (now.hour, now.minute) < TRADING_UTC[1]


def real_errors(stderr: str) -> list[str]:
    """The `error:` / `ERROR:` lines a restore is not expected to print."""
    lines = [line.strip() for line in stderr.splitlines() if re.search(r"\berror:", line, re.I)]
    return [line for line in lines if not any(known.search(line) for known in IGNORABLE)]


def differences(before: Mapping[str, Any], after: Mapping[str, Any], at: str = "") -> list[str]:
    """Every leaf where the two records disagree, as `path: before -> after`."""
    found: list[str] = []
    for key in sorted({*before, *after}):
        path, old, new = f"{at}{key}", before.get(key), after.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            found += differences(old, new, f"{path}.")
        elif isinstance(old, list) and isinstance(new, list):
            found += [f"{path}: lost {item}" for item in old if item not in new]
            found += [f"{path}: gained {item}" for item in new if item not in old]
        elif old != new:
            found.append(f"{path}: {old} -> {new}")
    return found


class Docker:
    """The docker commands of the migration, every one through `runner`."""

    def __init__(self, runner: Runner, sleep: Callable[[float], None] = time.sleep) -> None:
        self.runner, self.sleep = runner, sleep

    def call(self, *args: str, timeout: float = QUICK, **more: Any) -> Result:
        return self.runner(["docker", *args], timeout, **more)

    def must(self, what: str, *args: str, timeout: float = QUICK, **more: Any) -> str:
        done = self.call(*args, timeout=timeout, **more)
        if done.returncode != 0:
            said = (done.stderr.strip() or done.stdout.strip() or "no output")[-1500:]
            raise MajorError(f"{what} failed (exit {done.returncode}): {said}")
        return done.stdout.strip()

    def volume_exists(self, name: str) -> bool:
        listed = self.must("listing the volumes", "volume", "ls", "--format", "{{.Name}}")
        return name in listed.splitlines()

    def holds(self, volume: str, image: str, path: str) -> bool:
        """Whether `path` is a file with something in it, inside `volume`, read-only."""
        argv = ["run", "--rm", "--network", "none", "-v", f"{volume}:/v:ro", "--entrypoint", "sh"]
        script = f"if [ -s /v/{path} ]; then echo yes; else echo no; fi"
        return self.must(f"looking into {volume}", *argv, image, "-c", script) == "yes"

    def using(self, volume: str, *more: str) -> list[str]:
        out = self.must("listing containers", "ps", "-q", "--filter", f"volume={volume}", *more)
        return out.split()

    def service(self, name: str) -> list[str]:
        """The running containers of this project's compose service."""
        label = "label=com.docker.compose"
        named = ["--filter", f"{label}.project={PROJECT}", "--filter", f"{label}.service={name}"]
        return self.must("listing containers", "ps", "-q", *named).split()

    def memory_cap(self, container: str) -> str:
        """Read off the container: a PC's .env may set another cap than compose's default,
        which a report of the move once gave instead. Never a reason to fail the run."""
        said = self.call("inspect", "-f", "{{.HostConfig.Memory}}", container)
        if said.returncode != 0 or not said.stdout.strip().isdigit():
            return "unknown"
        cap = int(said.stdout)
        return f"{cap // 1024**2} MB" if cap else "none"

    def stop(self, container: str) -> None:
        self.must(f"stopping {container}", "stop", "-t", "240", container)

    def remove(self, container: str) -> None:
        """Remove one of the two containers this script names, if it is there."""
        self.call("stop", "-t", "240", container)
        self.call("rm", "-f", container)

    def wait_ready(self, container: str, plan: Plan) -> None:
        """Until the real server answers. Over TCP: initdb's temporary one has only a socket."""
        probe = ["exec", container, "pg_isready", "-h", "127.0.0.1", "-U", plan.user]
        for _ in range(READY_TRIES):
            if self.call(*probe, "-d", plan.database).returncode == 0:
                return
            state = self.call("inspect", "-f", "{{.State.Running}}", container)
            if state.returncode != 0 or state.stdout.strip() == "false":
                break
            self.sleep(1)
        logs = self.call("logs", "--tail", "20", container)
        raise MajorError(f"{container} never became ready: {(logs.stderr or logs.stdout)[-1500:]}")

    def sql(self, container: str, plan: Plan, statement: str, timeout: float = HEAVY) -> str:
        """One fresh `psql` session, the statement on stdin."""
        argv = ["exec", "-i", container, "psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
        named = [*argv, "-h", "127.0.0.1", "-U", plan.user, "-d", plan.database]
        return self.must(f"SQL in {container}", *named, timeout=timeout, stdin=statement)


def server_argv(plan: Plan, name: str, volume: str, mount: str, image: str) -> list[str]:
    """A server nothing outside its container can reach, sized for bulk work."""
    return [
        *("run", "-d", "--name", name, "--network", "none"),
        *("--memory", plan.memory, "--memory-swap", plan.memory, "--shm-size", "256m"),
        *("-v", f"{volume}:{mount}", "-v", f"{plan.backup_dir}:/backup"),
        *("-e", "POSTGRES_USER", "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB"),
        *(("-e", f"PGDATA={FILLING_DIR}") if name == TARGET else ()),
        *(image, "postgres", "-c", "shared_buffers=256MB", "-c", "maintenance_work_mem=256MB"),
        *("-c", "max_wal_size=4GB", "-c", "max_parallel_workers_per_gather=0"),
        # No background jobs: a compression policy firing mid-run would change the record.
        *("-c", "timescaledb.telemetry_level=off", "-c", "timescaledb.max_background_workers=0"),
    ]


def server_env(plan: Plan) -> dict[str, str]:
    """Handed over in the environment, so the password is on no command line."""
    return {
        "POSTGRES_USER": plan.user,
        "POSTGRES_PASSWORD": plan.password,
        "POSTGRES_DB": plan.database,
    }


def record(docker: Docker, container: str, plan: Plan) -> dict[str, Any]:
    """What a server holds, in the form `differences` compares."""
    tables: dict[str, dict[str, Any]] = {}
    for name in docker.sql(container, plan, TABLES_SQL).splitlines():
        row = docker.sql(
            container,
            plan,
            f"{SESSION} SELECT count(*), coalesce(sum(hashtextextended(t::text, 0)), 0) "
            f'FROM public."{name}" t',
        )
        rows, _, digest = row.partition("|")
        tables[name] = {"rows": int(rows), "hash": digest}
    if not tables:
        raise MajorError(f"{container} holds no tables")
    schema = json.loads(docker.sql(container, plan, f"{SESSION} {SCHEMA_SQL}"))
    return {"tables": tables, **schema}


class Migration:
    def __init__(
        self,
        plan: Plan,
        docker: Docker,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        free: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
        say: Callable[[str], None] = lambda line: print(line, flush=True),
    ) -> None:
        self.plan, self.docker, self.now, self.free, self.say = plan, docker, now, free, say
        self.report: dict[str, Any] = {
            "old_volume": plan.old_volume,
            "new_volume": plan.new_volume,
            "old_image": plan.old_image,
            "new_image": plan.new_image,
            "rehearsal": plan.rehearse,
            "steps": [],
        }
        self.stopped: list[str] = []

    def step(self, text: str) -> None:
        at = self.now().isoformat(timespec="seconds")
        self.report["steps"].append(f"{at} {text}")
        self.say(f"db-major: {text}")

    # --- what is there --------------------------------------------------------------

    def pull(self, image: str) -> None:
        """Fetch `image` unless it is here. A PC that sleeps mid-download cuts it short."""
        if self.docker.call("image", "inspect", image).returncode == 0:
            return
        self.step(f"pulling {image}")
        for _ in range(PULL_TRIES - 1):
            done = self.docker.call("pull", "-q", image, timeout=HEAVY)
            if done.returncode == 0:
                return
            self.step(f"the download broke off, trying again: {done.stderr.strip()[-300:]}")
            self.docker.sleep(PULL_PAUSE)
        self.docker.must(f"pulling {image}", "pull", "-q", image, timeout=HEAVY)

    def new_ready(self) -> bool:
        path = f"{NEW_MAJOR}/docker/PG_VERSION"
        there = self.docker.volume_exists(self.plan.new_volume)
        return there and self.docker.holds(self.plan.new_volume, self.plan.new_image, path)

    def old_holds_data(self) -> bool:
        there = self.docker.volume_exists(self.plan.old_volume)
        return there and self.docker.holds(self.plan.old_volume, self.plan.new_image, "PG_VERSION")

    # --- the new volume -------------------------------------------------------------

    def drop_unfinished(self) -> None:
        """Remove the new volume, only where this script made it and never finished it."""
        volume = self.plan.new_volume
        self.docker.remove(TARGET)
        if not self.docker.volume_exists(volume):
            return
        form = f'{{{{index .Labels "{LABEL}"}}}}'
        label = self.docker.must(f"reading {volume}", "volume", "inspect", "-f", form, volume)
        if label != "filling":
            raise MajorError(f"volume {volume} was not made by this script; look at it first")
        for container in self.docker.using(volume, "-a"):
            self.docker.must("removing what uses the new volume", "rm", "-f", container)
        self.docker.must(f"removing the unfinished {volume}", "volume", "rm", volume)

    def fill(self) -> None:
        """An empty server of the new major, on a new volume, out of the service's sight."""
        plan = self.plan
        self.docker.must(
            "creating the new volume",
            *("volume", "create", "--label", f"{LABEL}=filling", plan.new_volume),
        )
        argv = server_argv(plan, TARGET, plan.new_volume, NEW_MOUNT, plan.new_image)
        self.docker.must("starting the new version", *argv, env=server_env(plan))
        self.docker.wait_ready(TARGET, plan)

    def finish(self) -> None:
        """Put the filled folder where the service looks."""
        self.docker.stop(TARGET)
        self.docker.must("removing the filling container", "rm", TARGET)
        mount = ["-v", f"{self.plan.new_volume}:{NEW_MOUNT}", "--entrypoint", "mv"]
        self.docker.must(
            "moving the new data into place",
            *("run", "--rm", "--network", "none", *mount, self.plan.new_image),
            *("-T", FILLING_DIR, READY_DIR),
        )

    # --- the carry-over -------------------------------------------------------------

    def quiesce(self) -> None:
        """Stop what writes, then whatever else has the old volume open."""
        if not self.plan.rehearse:
            for container in self.docker.service("app"):
                self.docker.stop(container)
                self.stopped.append(container)
        for container in self.docker.using(self.plan.old_volume):
            self.docker.stop(container)
        self.step("stopped the writers and the old database")

    def open_old(self) -> None:
        plan = self.plan
        argv = server_argv(plan, SOURCE, plan.old_volume, OLD_MOUNT, plan.old_image)
        self.docker.must("starting the old version alone", *argv, env=server_env(plan))
        self.docker.wait_ready(SOURCE, plan)
        behind = self.docker.sql(
            SOURCE,
            plan,
            "SELECT installed_version FROM pg_available_extensions WHERE name = 'timescaledb' "
            "AND installed_version <> default_version",
        )
        if behind:
            self.docker.sql(SOURCE, plan, "ALTER EXTENSION timescaledb UPDATE")
            self.step(f"updated TimescaleDB from {behind} on the old volume")

    def check_space(self) -> None:
        plan = self.plan
        size = int(self.docker.sql(SOURCE, plan, "SELECT pg_database_size(current_database())"))
        free = self.free(plan.backup_dir)
        self.report["database_bytes"] = size
        if free < size * SPACE_FACTOR:
            raise MajorError(
                f"{plan.backup_dir} has {free / GIB:.1f} GiB free, and a {size / GIB:.1f} GiB "
                f"database needs {SPACE_FACTOR} times its size"
            )

    def back_up(self, before: Mapping[str, Any]) -> str:
        """Dump with the new major's tools, as PostgreSQL's upgrade notes ask. Its name."""
        plan, stamp = self.plan, self.now().strftime("%Y%m%dT%H%M%SZ")
        name = f"{plan.database}-pg{OLD_MAJOR}-{stamp}"
        tool = [
            "run",
            "--rm",
            "--network",
            f"container:{SOURCE}",
            "-v",
            f"{plan.backup_dir}:/backup",
        ]
        login = ["-h", "127.0.0.1", "-U", plan.user]
        self.docker.must(
            "dumping the database",
            *(*tool, plan.new_image, "pg_dump", *login, "-Fc", "-f", f"/backup/{name}.dump"),
            plan.database,
            timeout=HEAVY,
        )
        self.docker.must(
            "dumping the logins",
            *(*tool, plan.new_image, "pg_dumpall", *login, "--globals-only"),
            *("-f", f"/backup/{name}.globals.sql"),
        )
        (plan.backup_dir / f"{name}.json").write_text(
            json.dumps(before, indent=2) + "\n", encoding="utf-8"
        )
        self.report["backup"] = str(plan.backup_dir / f"{name}.dump")
        return name

    def restore(self, name: str) -> None:
        """Serial: a parallel restore once broke TimescaleDB's catalog (scripts/handoff.py)."""
        plan, inside = self.plan, ["exec", TARGET]
        login = ["-h", "127.0.0.1", "-U", plan.user, "-d", plan.database]
        logins = self.docker.call(
            *inside, "psql", "-X", "-q", *login, "-f", f"/backup/{name}.globals.sql"
        )
        if logins.returncode != 0 or (wrong := real_errors(logins.stderr)):
            raise MajorError(f"restoring the logins failed: {wrong or logins.stderr[-1500:]}")
        self.docker.sql(TARGET, plan, "CREATE EXTENSION IF NOT EXISTS timescaledb")
        self.docker.sql(TARGET, plan, "SELECT timescaledb_pre_restore()")
        done = self.docker.call(
            *inside, "pg_restore", "-Fc", *login, f"/backup/{name}.dump", timeout=HEAVY
        )
        wrong = real_errors(done.stderr)
        if done.returncode not in (0, 1) or wrong or (done.returncode and not done.stderr):
            raise MajorError(f"pg_restore failed: {wrong[:5] or done.stderr[-1500:]}")
        self.docker.sql(TARGET, plan, "SELECT timescaledb_post_restore()")
        self.docker.sql(TARGET, plan, "ANALYZE")

    def start_service(self) -> None:
        """`db` as compose defines it, then one row written, read back and dropped."""
        up = ["compose", "up", "-d", "--wait", "db"]
        self.docker.must("starting db from compose", *up, timeout=HEAVY)
        running = self.docker.service("db")
        if len(running) != 1:
            raise MajorError(f"compose runs {len(running)} db containers")
        said = self.docker.sql(
            running[0],
            self.plan,
            "CREATE TABLE public.db_major_probe (n int); INSERT INTO public.db_major_probe "
            "VALUES (1); SELECT n, current_setting('server_version_num')::int / 10000 "
            "FROM public.db_major_probe; DROP TABLE public.db_major_probe;",
        )
        if said != f"1|{NEW_MAJOR}":
            raise MajorError(f"the started db answered {said!r}, not a row from {NEW_MAJOR}")
        self.step(f"db runs from compose on PostgreSQL {NEW_MAJOR}, and writes and reads")
        self.step(f"db's memory cap on this PC: {self.docker.memory_cap(running[0])}")

    def put_back(self) -> bool:
        """Undo: the unfinished volume goes, and the old version runs again. Whether it does."""
        self.docker.remove(SOURCE)
        clean = True
        try:
            self.drop_unfinished()
        except MajorError as exc:
            self.step(f"could not clear the new volume: {exc}")
            clean = False
        if self.plan.rehearse:
            return clean
        ROLLBACK_FILE.parent.mkdir(parents=True, exist_ok=True)
        ROLLBACK_FILE.write_text(rollback_compose(self.plan), encoding="utf-8")
        files = ["-f", str(REPO_ROOT / "docker-compose.yml"), "-f", str(ROLLBACK_FILE)]
        up = self.docker.call("compose", *files, "up", "-d", "--wait", "db", timeout=HEAVY)
        if up.returncode != 0:
            self.step(f"the old version did NOT start again: {up.stderr[-1500:]}")
            return False
        self.restart_writers()
        self.step(f"PostgreSQL {OLD_MAJOR} runs again on {self.plan.old_volume}")
        return clean

    def restart_writers(self) -> None:
        for container in self.stopped:
            if self.docker.call("start", container).returncode != 0:
                self.step(f"could not start {container} again; start `app` from compose")

    def carry_over(self) -> None:
        self.quiesce()
        self.docker.remove(SOURCE)
        self.drop_unfinished()
        self.open_old()
        self.check_space()
        before = self.report["before"] = record(self.docker, SOURCE, self.plan)
        rows = sum(table["rows"] for table in before["tables"].values())
        self.step(f"recorded {len(before['tables'])} tables, {rows} rows")
        name = self.back_up(before)
        self.step(f"backed up to {self.report['backup']}")
        self.docker.remove(SOURCE)
        self.fill()
        self.restore(name)
        self.step(f"restored into {self.plan.new_volume}")
        after = self.report["after"] = record(self.docker, TARGET, self.plan)
        changed = self.report["differences"] = differences(before, after)
        if changed:
            raise MajorError(f"the restored copy differs: {'; '.join(changed[:10])}")
        self.step("the restored copy equals the original")
        self.finish()
        if not self.plan.rehearse:
            self.start_service()

    def migrate(self) -> int:
        plan = self.plan
        if not plan.rehearse and may_trade(self.now()):
            raise Refused("the paper loop may trade now; run this outside US market hours")
        if not self.docker.volume_exists(plan.old_volume):
            self.report["state"] = "no-old-data"
            self.step(f"no volume {plan.old_volume} on this PC: nothing to carry over")
            return OK
        self.pull(plan.new_image)
        if self.new_ready():
            self.report["state"] = "already"
            self.step(f"{plan.new_volume} already holds PostgreSQL {NEW_MAJOR} data")
            return OK
        if not self.old_holds_data():
            self.report["state"] = "no-old-data"
            self.step(f"{plan.old_volume} holds no database: nothing to carry over")
            return OK
        self.pull(plan.old_image)
        plan.backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.carry_over()
        # Ctrl-C included: whatever ended the run, the old version comes back first.
        except BaseException as exc:
            self.report["error"] = str(exc) or type(exc).__name__
            self.step(f"FAILED: {self.report['error']}")
            back = self.put_back()
            self.report["state"] = "old-version-back" if back else "stranded"
            if not isinstance(exc, MajorError):
                raise
            return FAILED if back else STRANDED
        self.report["state"] = "migrated"
        # After the point of no return: a writer that will not start is no reason to go back.
        self.restart_writers()
        return OK

    def init(self) -> int:
        """An empty database on the new volume, for a PC that never had one."""
        self.pull(self.plan.new_image)
        if self.new_ready():
            self.report["state"] = "already"
            self.step(f"{self.plan.new_volume} is there already")
            return OK
        if self.old_holds_data():
            raise MajorError(
                f"{self.plan.old_volume} holds a PostgreSQL {OLD_MAJOR} database: "
                "`python scripts/db-major.py migrate` carries it over"
            )
        self.plan.backup_dir.mkdir(parents=True, exist_ok=True)
        self.drop_unfinished()
        self.fill()
        self.finish()
        self.report["state"] = "initialised"
        self.step(f"{self.plan.new_volume} holds an empty PostgreSQL {NEW_MAJOR} database")
        return OK


def rollback_compose(plan: Plan) -> str:
    """The compose override that runs `db` as it ran before: the old image on the old volume."""
    return (
        "# Written by scripts/db-major.py: the old version, put back after a failed migration.\n"
        "services:\n"
        "  db:\n"
        f"    image: {plan.old_image}\n"
        "    entrypoint: !override [docker-entrypoint.sh]\n"
        "    volumes: !override\n"
        f"      - old:{OLD_MOUNT}\n"
        "volumes:\n"
        "  old:\n"
        f"    name: {plan.old_volume}\n"
        "    external: true\n"
    )


def build_plan(args: argparse.Namespace, docker: Docker) -> Plan:
    """The volumes named, and the images and login compose resolves from this checkout."""
    if args.rehearse and OLD_VOLUME in (args.old_volume, args.new_volume):
        raise MajorError("a rehearsal works on a copy: name another --old-volume")
    if args.rehearse and args.new_volume == NEW_VOLUME:
        raise MajorError("a rehearsal fills a scratch volume: name another --new-volume")
    old, new = images((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    resolved = docker.must("reading compose", "compose", "config", "--format", "json", "db")
    login = json.loads(resolved)["services"]["db"]["environment"]
    return Plan(
        old_volume=args.old_volume,
        new_volume=args.new_volume,
        old_image=old,
        new_image=new,
        backup_dir=args.backup_dir.resolve(),
        user=login["POSTGRES_USER"],
        password=login["POSTGRES_PASSWORD"],
        database=login["POSTGRES_DB"],
        rehearse=args.rehearse,
        memory=args.memory,
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("command", choices=("migrate", "init", "check"))
    parser.add_argument("--backup-dir", type=Path, default=Path.home() / "ibkr_trader-backups")
    parser.add_argument("--old-volume", default=OLD_VOLUME)
    parser.add_argument("--new-volume", default=NEW_VOLUME)
    parser.add_argument("--memory", default="2g", help="cap of each server this starts")
    parser.add_argument(
        "--rehearse", action="store_true", help="work on copies; touch no compose service"
    )
    return parser.parse_args(argv)


def recorded_as_moved(artifact: Path, old_volume: str, new_volume: str) -> bool:
    """Whether a run here finished moving `old_volume` to `new_volume`, by its own record."""
    try:
        said = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    moved = ("migrated", old_volume, new_volume)
    return (said.get("state"), said.get("old_volume"), said.get("new_volume")) == moved


def check(docker: Docker, old_volume: str, new_volume: str, artifact: Path) -> int:
    """Whether this PC still holds a database nobody carried over. It needs no login and no
    download: the new image is only asked for where a new volume, which it made, exists. The
    record comes first, since a PC long since moved may have Docker stopped."""
    if recorded_as_moved(artifact, old_volume, new_volume):
        print(f"db-major check: {old_volume} was carried over to {new_volume} ({artifact})")
        return OK
    _, image = images((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    ready = f"{NEW_MAJOR}/docker/PG_VERSION"
    try:
        if not docker.volume_exists(old_volume):
            print(f"db-major check: no volume {old_volume} here, nothing to carry over")
            return OK
        if docker.volume_exists(new_volume) and docker.holds(new_volume, image, ready):
            print(f"db-major check: {old_volume} was carried over to {new_volume}")
            return OK
    except MajorError as exc:
        print(f"db-major check: FAILED: {exc}")
        return FAILED
    print(
        f"db-major check: FAILED: {old_volume} is here and was never carried over to PostgreSQL "
        f"{NEW_MAJOR}: `python scripts/db-major.py migrate` does it"
    )
    return FAILED


def write_artifact(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(
    argv: list[str] | None = None,
    runner: Runner = run_command,
    artifact: Path = ARTIFACT,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = parse_args(argv)
    docker = Docker(runner)
    if args.command == "check":
        return check(docker, args.old_volume, args.new_volume, artifact)
    report: dict[str, Any] = {"state": "failed"}
    code = FAILED
    try:
        migration = Migration(build_plan(args, docker), docker, now=now)
        report = migration.report
        report["state"] = "failed"
        code = migration.migrate() if args.command == "migrate" else migration.init()
    except Refused as exc:
        report.update(state="refused", error=str(exc))
        code = REFUSED
    except MajorError as exc:
        report["error"] = str(exc)
    finally:
        report.update(command=args.command, exit_code=code, at=now().isoformat())
        # A later no-op must not erase what the migration recorded: the acceptance check and
        # the clean-up a month on read it.
        if not (report["state"] == "already" and artifact.exists()):
            write_artifact(artifact, report)
    said = report.get("error") or report["state"]
    print(f"db-major {args.command}: {'' if code == OK else 'FAILED: '}{said} ({artifact})")
    return code


if __name__ == "__main__":
    sys.exit(main())

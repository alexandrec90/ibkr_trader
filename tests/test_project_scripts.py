"""Tests for `scripts/docker-down.py` and `scripts/snapshot-monthly.py`.

Both scripts exist because VS Code tasks were carrying logic that belonged in Python:
`docker-down.py` satisfies the shared "Docker: Stop Stack" contract so the profile
handling stops living in a task string, and `snapshot-monthly.py` replaces a six-task
`dependsOn` chain whose ingest link was a pwsh one-liner doing `$LASTEXITCODE`
arithmetic inside a JSON string.

The point of moving them here is that the logic becomes assertable. These tests do not
run Docker or touch a database — everything worth checking is in the pure planning
functions, which is why the scripts expose them.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_script(relpath: str):
    """Import a hyphen-named script from `scripts/`.

    `docker-down.py` is not a legal module name, so it cannot be imported normally.
    The module is registered in `sys.modules` before `exec_module` runs because
    `@dataclass` resolves its string annotations by looking the defining module up by
    name — exec'ing first fails inside `dataclasses` with a traceback pointing at
    CPython internals rather than at the loader.
    """
    path = REPO_ROOT / relpath
    name = path.stem.replace("-", "_")
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {relpath}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


docker_down = load_script("scripts/docker-down.py")
snapshot = load_script("scripts/snapshot-monthly.py")


# --- docker-down ------------------------------------------------------------


def test_teardown_covers_every_profile_the_compose_file_defines():
    """A bare `docker compose down` leaves profiled services running and exits 0.

    `ib-gateway` is under the `ibkr` profile and `app` under `app`
    (docker-compose.yml), so the old task's success meant "the db stopped" while the
    heaviest container — a full Java GUI plus VNC — kept its RAM on a machine
    CLAUDE.md describes as memory-constrained.
    """
    argv = docker_down.compose_argv()
    assert argv[:2] == ["docker", "compose"]
    assert argv[-1] == "down"
    for profile in ("ibkr", "app"):
        assert argv[argv.index(profile) - 1] == "--profile"


def test_teardown_never_destroys_volumes():
    """`pgdata` holds the ingested bar history; re-ingesting it is hours against
    rate-limited APIs. This runs from a one-click task over a project picker, so the
    wrong entry must not be able to cost that."""
    for profiles in ((), ("ibkr", "app")):
        assert not ({"-v", "--volumes"} & set(docker_down.compose_argv(profiles)))


def test_health_artifact_survives_a_container_rebuild():
    """`up --build` recreates the app container, wiping anything in the image's filesystem.

    The scheduler's health artifact has to outlive that or every deploy resets each job to
    "never-run" for a full cadence, which is exactly as uninformative as the silent failures
    it exists to surface. A named volume keeps it (and keeps the appuser ownership the
    Dockerfile sets, which a bind mount would not).
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    assert "applogs" in compose["volumes"]
    assert "applogs:/app/logs" in compose["services"]["app"]["volumes"]


def test_the_db_caps_the_memory_timescaledb_tune_would_claim():
    """timescaledb-tune sizes shared_buffers to 25% of what Docker shows it: ~1 GB resident
    inside the 4 GB WSL VM of a 16 GB machine, for a ~1.2 GB database. Only a `-c` on the
    command line beats the tuned postgresql.conf already in the pgdata volume.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    command = compose["services"]["db"]["command"]

    assert command[0] == "postgres"
    assert "shared_buffers=${DB_SHARED_BUFFERS:-256MB}" in command
    assert "maintenance_work_mem=${DB_MAINTENANCE_WORK_MEM:-128MB}" in command


def test_one_query_over_every_price_bars_chunk_fits_the_db_cap():
    """price_bars has ~790 monthly chunks, and a backend holds executor state for each one a
    query touches. Parallel workers each hold their own copy, and chunkwise aggregation adds a
    hash table per chunk: an unbounded `GROUP BY` over the table peaked at 405 MiB anonymous
    on top of ~285 MiB of shared memory, and on 2026-10-19 one OOM-killed Postgres under the
    768m cap mid-snapshot. With both off the same query peaks at 147 MiB.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    command = compose["services"]["db"]["command"]

    assert "max_parallel_workers_per_gather=${DB_MAX_PARALLEL_WORKERS_PER_GATHER:-0}" in command
    assert "timescaledb.enable_chunkwise_aggregation=${DB_CHUNKWISE_AGGREGATION:-off}" in command


def test_the_app_is_capped_inside_the_shared_vm_without_swap():
    """`serve` shares one 4 GB WSL VM with every project's containers. Uncapped, it ran the
    VM out of memory and swap on 2026-10-09 and froze Docker's engine for all of them. The
    cap keeps an overrun inside its own cgroup, and a swap limit equal to it keeps the
    overrun from moving into the VM's swap instead.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    app = compose["services"]["app"]

    assert app["mem_limit"] == "${APP_MEM_LIMIT:-1536m}"
    assert app["memswap_limit"] == app["mem_limit"]


def test_the_db_is_capped_inside_the_shared_vm_without_swap():
    """657 MiB resident minutes after a VM boot on 2026-10-09, uncapped. With `app`'s cap and
    the other projects' 512m caps, it must leave the 4 GB VM room for dockerd and the kernel.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    db = compose["services"]["db"]

    assert db["mem_limit"] == "${DB_MEM_LIMIT:-768m}"
    assert db["memswap_limit"] == db["mem_limit"]


def test_the_gateway_logs_in_afresh_every_sunday():
    """IBKR voids the gateway's auto-restart token every Sunday ~01:00 ET. With only the
    nightly AUTO_RESTART_TIME, the restart after it opened the login dialog and stayed
    logged out: on 2026-12-21 `paper` failed from the open with no API handshake. IBC's
    Sunday cold restart (the image's TWS_COLD_RESTART) is the full logon that renews it,
    and it must fall after 01:00 ET in the container's TIME_ZONE.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["services"]["ib-gateway"]["environment"]

    assert env["TIME_ZONE"] == "America/Montreal"
    hours, minutes = (int(part) for part in env["TWS_COLD_RESTART"].split(":"))
    assert (hours, minutes) > (1, 0)
    assert (hours, minutes) < (23, 59)


def test_starting_the_app_starts_the_gateway_where_paper_trading_is_on():
    """devkit's collectors job keeps the stack up by naming `app` alone. On 2026-12-23 a
    `docker stop` of every container, which `unless-stopped` never undoes, was followed by
    `app` and `db` coming back without ib-gateway, and `paper` failed at the next open.

    Compose starts a profiled dependency only while its profile is active, and naming a
    service activates that service's own profiles, so the two must share one exactly where
    PAPER_TRADING_ENABLED is true. Elsewhere `required: false` lets compose skip it.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    app, gateway = compose["services"]["app"], compose["services"]["ib-gateway"]
    switch = "${PAPER_TRADING_ENABLED:-false}"

    def shared(paper: str) -> set[str]:
        profiles = {profile.replace(switch, paper) for profile in gateway["profiles"]}
        return profiles & set(app["profiles"])

    assert app["depends_on"]["ib-gateway"] == {"condition": "service_started", "required": False}
    assert shared("true")
    assert not shared("false")


def test_every_compose_service_is_capped_inside_the_shared_vm():
    """One uncapped service is enough to run the shared 4 GB VM out of memory and freeze
    Docker's engine for every project, so a new service must arrive with its own cap."""
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    for name, service in compose["services"].items():
        assert service.get("mem_limit"), f"{name} has no mem_limit"
        assert service.get("memswap_limit") == service["mem_limit"], name


def test_the_image_installs_the_archive_extra_serve_needs():
    """`serve` registers the archive jobs unconditionally and the `social` poll reads
    social-scraper's export back through the archive store, so with ARCHIVE_BACKEND=s3 the
    image needs boto3 and pyarrow. A bare `uv sync --no-dev` left them out, and `social`
    failed every run with "the s3 archive backend needs the archive extra" (October 2026),
    leaving `social_posts` empty while every other poll stayed green.
    """
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    syncs = [
        line for line in dockerfile.splitlines() if line.startswith("RUN") and "uv sync" in line
    ]

    assert syncs, "the Dockerfile no longer installs with uv sync"
    for line in syncs:
        assert "--extra archive" in line or "--all-extras" in line, line


def test_the_deployed_scheduler_migrates_before_it_serves():
    """A redeploy is `docker compose up -d --build` and nothing else: devkit's collectors.py
    rebuilds `app` onto merged code that way. Nothing in that path ran `alembic upgrade head`,
    so merged migration c0d1e2f3a4b5 never reached the database (2026-10-11) and the container
    ran models ahead of its schema. Both the compose command and the image's own CMD migrate.
    """
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmds = [line for line in dockerfile.splitlines() if line.startswith("CMD")]

    assert compose["services"]["app"]["command"] == ["ibkr-trader", "serve", "--migrate"]
    assert cmds == ['CMD ["ibkr-trader", "serve", "--migrate"]']


def test_the_image_carries_the_migrations_serve_runs():
    """`--migrate` resolves the chain beside `src/` (db/migrate.py), so the image must copy
    `migrations/` next to `src/`, and the build-context allowlist must let it in."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    ignore = (REPO_ROOT / "Dockerfile.dockerignore").read_text(encoding="utf-8")

    assert "COPY ibkr_trader/migrations ./migrations" in dockerfile
    assert "COPY ibkr_trader/src ./src" in dockerfile
    assert "!ibkr_trader/migrations" in ignore.splitlines()


def test_db_only_teardown_leaves_the_profiled_services_alone():
    assert docker_down.compose_argv(()) == ["docker", "compose", "down"]


def test_unexpected_task_arguments_do_not_become_a_usage_error(monkeypatch):
    """devkit's docker-maint.py forwards whatever the shared task passed.

    The action sends nothing today, but a future argument must not turn into argparse
    exiting 2 — which the task would surface as a teardown failure whose body is a
    usage message and whose cause is in another repo.
    """
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(docker_down.subprocess, "run", fake_run)
    assert docker_down.main(["--some-future-flag"]) == 0
    assert seen["cmd"][-1] == "down"


# --- snapshot-monthly: the plan ---------------------------------------------


def test_the_ritual_runs_in_the_order_the_data_requires():
    """Migrations before ingest, prices before aggregation, snapshot last.

    This ordering was previously expressed only as `dependsOn` edges across five
    hidden tasks, so it could not be read in one place or checked at all.
    """
    names = [step.name for step in snapshot.plan()]
    assert names.index("apply-migrations") < names.index("ingest-fmp-prices")
    assert names.index("ingest-yahoo-prices") < names.index("aggregate-tickers")
    assert names[-1] == "snapshot-run"


def test_postgres_is_started_and_then_waited_for():
    """`up -d` returns before the database accepts connections, so the migration step
    that follows it would race. The old task chain had no wait at all."""
    names = [step.name for step in snapshot.plan()]
    assert names[:2] == ["start-postgres", "wait-for-postgres"]


def test_skip_ingest_drops_only_the_ingest_steps():
    names = [step.name for step in snapshot.plan(skip_ingest=True)]
    assert "ingest-fmp-prices" not in names
    assert "aggregate-tickers" not in names
    # The parts that make the snapshot valid at all are not optional.
    assert names[:3] == ["start-postgres", "wait-for-postgres", "apply-migrations"]
    assert names[-1] == "snapshot-run"


def test_both_price_ingests_run_even_if_one_fails():
    """The pwsh one-liner's actual semantics, preserved: run both, then fail if either
    did. They are independent sources and a partial month is still worth having —
    which is why they are the only tolerated failures."""
    assert snapshot.TOLERATED == frozenset({"ingest-fmp-prices", "ingest-yahoo-prices"})


def test_a_failed_migration_is_not_tolerated():
    """Ingesting into a schema that does not match the models corrupts the month
    rather than skipping it."""
    assert "apply-migrations" not in snapshot.TOLERATED
    assert "snapshot-run" not in snapshot.TOLERATED


def test_plan_is_pure_and_runs_nothing(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("plan() must not execute anything")

    monkeypatch.setattr(snapshot.subprocess, "run", explode)
    assert snapshot.plan()


def test_dry_run_prints_the_plan_without_executing(monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise AssertionError("--dry-run must not execute anything")

    monkeypatch.setattr(snapshot.subprocess, "run", explode)
    assert snapshot.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "nothing will run" in out
    assert "snapshot-run" in out


def test_full_is_accepted_as_a_no_op(monkeypatch):
    """The task picker's affirming token. If argparse rejected it, the DEFAULT branch
    of the picker would be the one branch that always failed."""
    monkeypatch.setattr(snapshot.subprocess, "run", lambda *a, **k: None)
    assert snapshot.main(["--full", "--dry-run"]) == 0


# --- snapshot-monthly: the connection string --------------------------------


def test_the_environment_wins_over_the_default():
    """It used to be inlined in five task entries, credentials and all. A machine with
    a real `.env` must not be overridden by the fallback."""
    assert snapshot.database_url({"DATABASE_URL": "postgresql://elsewhere/db"}) == (
        "postgresql://elsewhere/db"
    )


def test_the_default_targets_the_non_standard_host_port():
    """5433, not 5432: another local Postgres owns the default (CLAUDE.md). Getting
    this wrong connects to the wrong database and reports success."""
    assert ":5433/" in snapshot.database_url({})


def test_an_empty_environment_value_falls_back_rather_than_connecting_to_nothing():
    assert snapshot.database_url({"DATABASE_URL": ""}) == snapshot.DEFAULT_DATABASE_URL


# --- snapshot-monthly: the interpreter --------------------------------------


def test_the_venv_interpreter_is_preferred(tmp_path):
    """VS Code launches tasks with its own PATH, not the venv's, so a bare `python`
    resolves to whatever the desktop picked and dies on the first project import."""
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_text("")
    assert snapshot.python_exe(tmp_path) == str(scripts / "python.exe")


def test_it_falls_back_to_the_current_interpreter(tmp_path):
    """Keeps the script runnable from an activated shell and in CI, where there is no
    `.venv/Scripts/python.exe` to find."""
    assert snapshot.python_exe(tmp_path) == sys.executable


# --- the artifact -----------------------------------------------------------


def test_a_clean_run_clears_the_artifact(monkeypatch, tmp_path):
    """Written on success too, empty. A stale artifact sends the next agent chasing a
    failure that is already fixed."""
    artifact = tmp_path / "snapshot-monthly.log"
    monkeypatch.setattr(snapshot, "ARTIFACT", artifact)
    artifact.write_text("# a failure from last month\n", encoding="utf-8")
    snapshot.write_artifact([])
    assert artifact.read_text(encoding="utf-8") == ""


def test_a_failing_step_names_itself_and_its_fix(monkeypatch, tmp_path):
    artifact = tmp_path / "snapshot-monthly.log"
    monkeypatch.setattr(snapshot, "ARTIFACT", artifact)
    snapshot.write_artifact(["# apply-migrations\n# fix: alembic upgrade head\nboom"])
    body = artifact.read_text(encoding="utf-8")
    assert "# source: scripts/snapshot-monthly.py" in body
    assert "# fix:" in body, "the artifact must say how to reproduce the failure"


@pytest.mark.parametrize("step", ["start-postgres", "apply-migrations", "snapshot-run"])
def test_every_step_carries_a_runnable_command(step):
    """A step whose argv is empty would `subprocess.run([])` and raise IndexError deep
    in the loop rather than reporting which step was misconfigured."""
    by_name = {s.name: s for s in snapshot.plan()}
    assert by_name[step].argv, f"{step} has no command"

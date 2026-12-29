"""The Tasks page's catalog and runner (web/tasks.py): what may run, and how a run is kept.

The HTTP routes over it are in test_web_app.py. One test starts a real (trivial) Python
subprocess, since the spawn helper is the part a fake cannot cover.
"""

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ibkr_trader.accounts import AccountType
from ibkr_trader.web import tasks
from ibkr_trader.web.tasks import (
    CATALOG,
    TASKS,
    Param,
    TaskBusy,
    TaskError,
    TaskRun,
    TaskRunner,
    TaskSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    module_name = Path(name).stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / name)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- the catalog -------------------------------------------------------------------------


def test_task_ids_are_unique():
    assert len(TASKS) == len(CATALOG)


def test_every_script_the_catalog_runs_exists():
    for spec in CATALOG:
        for part in spec.argv:
            if part.startswith("scripts/"):
                assert (REPO_ROOT / part).is_file(), f"{spec.id}: {part} is missing"


def test_ingest_modes_match_the_ingest_script():
    modes = _load_script("scripts/ingest-task.py").MODES
    assert set(tasks.INGEST_MODES) == set(modes)


def test_accounts_match_the_account_type_enum():
    assert set(tasks.ACCOUNTS) == {a.value for a in AccountType}


def test_universe_files_exist():
    for name in tasks.UNIVERSE_FILES:
        assert (REPO_ROOT / name).is_file(), name


def test_no_task_can_reach_the_paper_trading_loop():
    """The UI places no orders: no `paper` command, no `paper` scheduler job."""
    assert "paper" not in tasks.SCHEDULER_JOBS
    for spec in CATALOG:
        assert "paper" not in spec.argv, spec.id
        for param in spec.params:
            assert "paper" not in param.choices, spec.id


def _filled(spec: TaskSpec) -> dict[str, str]:
    """A value for each required parameter that has no default; the page asks for those."""
    sample = {"date": "2026-01-01", "text": "x"}
    return {p.name: sample[p.kind] for p in spec.params if p.required and not p.default}


def test_every_default_is_a_valid_value():
    for spec in CATALOG:
        spec.command(_filled(spec))  # raises TaskError on a default its own Param refuses


def test_a_required_value_without_a_default_must_be_entered():
    with pytest.raises(TaskError, match="Message is required"):
        TASKS["db-revision"].command({})
    with pytest.raises(TaskError, match="Window end is required"):
        TASKS["train-run"].command({})


# ---- coverage: every ad hoc script and CLI command is runnable from the page -------------

#: Scripts under scripts/ that have no catalog entry, and why. Anything else must have one.
SCRIPTS_NOT_IN_CATALOG = {
    "ui-task.py": "starts this UI",
    "ingest_fmp_tickers.py": "run by ingest-task.py's batch modes",
    "log-wrap.py": "a wrapper the other scripts call",
    "task-artifact-runner.py": "a wrapper the other scripts call",
    "devkit_manifest.py": "agent/CI tooling",
    "green-ref.py": "agent/CI tooling",
    "health.py": "devkit runs it every half hour",
    "db-major.py": "stops the database this UI reads; on devkit's scripts page",
    "handoff.py": "agent/CI tooling",
    "land.py": "agent/CI tooling",
    "land_check.py": "agent/CI tooling",
    "lint-all.py": "agent/CI tooling",
    "merge-dependabot-prs.py": "agent/CI tooling",
    "project_dependabot.py": "agent/CI tooling",
    "project_settings.py": "agent/CI tooling",
    "reorder-todo.py": "agent/CI tooling",
    "report-workflow-failure.py": "agent/CI tooling",
    "run-tests.py": "agent/CI tooling",
    "ship.py": "agent/CI tooling",
    "sync-codex-context.py": "agent/CI tooling",
    "sync-codex-hooks.py": "agent/CI tooling",
    "sync-devkit.py": "agent/CI tooling",
    "task_branch.py": "agent/CI tooling",
    "tidy-main.py": "agent/CI tooling",
}

#: `ibkr-trader` commands with no catalog entry of their own, and why.
COMMANDS_NOT_IN_CATALOG = {
    **{
        f"paper {name}": "the UI places no orders (owner's call)"
        for name in ("plan", "rebalance", "sync", "cancel", "halt", "resume")
    },
    "serve": "long-running; the start-scheduler task runs it in its container",
    "ui": "is this page",
    "questrade session": "answers another PC over SSH with a credential",
    "archive query": "free-form SQL",
    "archive bars": "run-job archive_bars",
    "archive raw": "run-job archive_raw",
    "report": "report task (report-task.py results)",
    "backtest run": "backtest-run task (backtest-task.py)",
    "backtest oos": "backtest-oos task (backtest-task.py)",
    "backtest lab": "report-lab task (report-task.py lab)",
    "backtest factor-report": "report task (report-task.py factor)",
    "snapshot run": "snapshot-monthly task",
    "questrade check": "questrade-check task (questrade-task.py)",
    "questrade plan": "the Questrade page",
    "questrade portfolio": "the Questrade page",
    **{
        f"ingest {name}": "run-job, or the ingest task (ingest-task.py)"
        for name in (
            "macro",
            "earnings-calendar",
            "buybacks",
            "news",
            "finnhub-news",
            "finnhub-backfill",
            "ipo",
            "index-membership",
            "index-prices",
            "ipo-prices",
            "social",
            "trends",
            "prices",
            "fundamentals",
            "fx",
        )
    },
}


def _cli_commands() -> set[str]:
    import typer

    from ibkr_trader.cli import app

    found: set[str] = set()

    def walk(command: Any, prefix: str) -> None:
        # Read as a group by its `commands`, not `isinstance(click.Group)`: typer 0.27
        # carries its own click, whose groups are no `click.Group`, so the whole tree
        # read as one command named "".
        subcommands = getattr(command, "commands", None)
        if isinstance(subcommands, dict):
            for name, sub in subcommands.items():
                walk(sub, f"{prefix} {name}".strip())
        else:
            found.add(prefix)

    walk(typer.main.get_command(app), "")
    return found


def test_every_script_is_in_the_catalog_or_says_why_not():
    scripts = {p.name for p in (REPO_ROOT / "scripts").glob("*.py")}
    run = {Path(part).name for spec in CATALOG for part in spec.argv if part.startswith("scripts/")}
    missing = scripts - run - set(SCRIPTS_NOT_IN_CATALOG)
    assert not missing, f"add a catalog entry (or a reason here) for: {sorted(missing)}"
    assert not set(SCRIPTS_NOT_IN_CATALOG) - scripts, "a listed script no longer exists"
    assert not set(SCRIPTS_NOT_IN_CATALOG) & run, "a listed script has an entry now"


def test_every_cli_command_is_in_the_catalog_or_says_why_not():
    commands = _cli_commands()
    cli = tuple(tasks.CLI)
    run = {
        " ".join(p for p in spec.argv[len(cli) :] if not p.startswith("-"))
        for spec in CATALOG
        if spec.argv[: len(cli)] == cli
    }
    missing = commands - run - set(COMMANDS_NOT_IN_CATALOG)
    assert not missing, f"add a catalog entry (or a reason here) for: {sorted(missing)}"
    assert not set(COMMANDS_NOT_IN_CATALOG) - commands, "a listed command no longer exists"


def test_new_entries_build_the_documented_command_lines():
    cli = [sys.executable, "-m", "ibkr_trader.cli"]
    assert TASKS["train-run"].command({"end": "2026-11-30"}) == [
        *cli,
        *("train", "run", "--start", "2015-01-01", "--end", "2026-11-30"),
    ]
    assert TASKS["backtest-compare"].command({"sort_by": "cagr"}) == [
        *cli,
        *("backtest", "compare", "--sort-by", "cagr"),
    ]
    assert TASKS["db-revision"].command({"message": "add_index"}) == [
        sys.executable,
        "scripts/db-revision.py",
        "-m",
        "add_index",
    ]
    assert TASKS["archive-restore-bars"].command({"start": "2020-01-01", "end": "2020-12-31"})[
        -4:
    ] == ["--start", "2020-01-01", "--end", "2020-12-31"]
    assert TASKS["report"].command({"view": "models"})[-1] == "models"


def test_the_monthly_snapshot_runs_the_snapshot_script_with_its_scope():
    argv = TASKS["snapshot-monthly"].command({"scope": "--skip-ingest"})
    assert argv == [sys.executable, "scripts/snapshot-monthly.py", "--skip-ingest"]


def test_run_job_passes_the_job_label_to_the_cli():
    argv = TASKS["run-job"].command({"job": "snapshot"})
    assert argv == [sys.executable, "-m", "ibkr_trader.cli", "run-job", "snapshot"]


def test_ingest_omits_an_empty_optional_value_and_passes_a_given_one():
    spec = TASKS["ingest"]
    assert spec.command({"mode": "social"})[-1] == "social"
    assert spec.command({"mode": "fmp-price-one", "arg": "NVDA"})[-2:] == ["--arg", "NVDA"]


def test_backtest_run_passes_every_option_in_order():
    argv = TASKS["backtest-run"].command({"strategy": "momentum", "account": "rrsp"})
    assert argv[2:] == [
        "run",
        "--strategy",
        "momentum",
        "--account",
        "rrsp",
        "--universe-file",
        "tickers-etfs.txt",
        "--start",
        "2008-06-02",
        "--eval-start",
        "2010-01-04",
        "--end",
        "2030-01-01",
    ]


# ---- parameter validation ----------------------------------------------------------------


CHOICE = Param("view", "View", choices=("a", "b"), default="a")
TEXT = Param("symbol", "Symbol", kind="text", flag="--symbol")
DATE = Param("end", "End", kind="date", flag="--end")
OPTIONAL = Param("arg", "Value", kind="text", flag="--arg", required=False)


def test_a_choice_outside_the_list_is_refused():
    assert CHOICE.argv("b") == ["b"]
    with pytest.raises(TaskError, match="View must be one of a, b"):
        CHOICE.argv("c")


@pytest.mark.parametrize(
    "value",
    ["-rf", "--universe-file", "a b", "x;rm", "$(id)", "a|b", "../etc", "x" * 65, "C:\\x"],
)
def test_free_text_cannot_be_an_option_a_path_or_a_shell_fragment(value):
    with pytest.raises(TaskError, match="Symbol must be"):
        TEXT.argv(value)
    # and the page cannot slip one in through a choice either
    with pytest.raises(TaskError):
        CHOICE.argv(value)


@pytest.mark.parametrize("value", ["NVDA", "RY.TO", "ml_lt_ridge", "BRK-B", "^GSPC", "sp500"])
def test_free_text_accepts_symbols_and_names(value):
    assert TEXT.argv(value) == ["--symbol", value]


def test_a_date_must_be_iso():
    assert DATE.argv("2026-11-30") == ["--end", "2026-11-30"]
    with pytest.raises(TaskError, match="YYYY-MM-DD"):
        DATE.argv("30/11/2026")


def test_a_required_value_cannot_be_blank_and_an_optional_one_is_dropped():
    with pytest.raises(TaskError, match="Symbol is required"):
        TEXT.argv("  ")
    assert OPTIONAL.argv("") == []
    assert OPTIONAL.argv(None) == []


def test_an_unknown_parameter_is_refused():
    spec = TaskSpec("t", "G", "T", "", ("prog",), (CHOICE,))
    with pytest.raises(TaskError, match="unknown parameter"):
        spec.command({"view": "a", "extra": "x"})


def test_to_json_describes_the_parameters_for_the_page():
    payload = TASKS["ingest"].to_json()
    assert payload["id"] == "ingest"
    mode, arg = payload["params"]
    assert mode["kind"] == "choice" and "social" in mode["choices"]
    assert arg == {
        "name": "arg",
        "label": "Value",
        "kind": "text",
        "choices": [],
        "default": "",
        "required": False,
        "help": "symbol, keyword or FX pair for the single-item modes",
    }
    assert "argv" not in payload  # the page never sees, or sends, a command line


# ---- the runner ----------------------------------------------------------------------------


class FakeProcess:
    def __init__(self, pid: int = 4242):
        self.pid = pid
        self.code: int | None = None
        self.waited = False

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.waited = True
        return self.code


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def _runner(tmp_path, processes=None, killed=None):
    spawned = []

    def spawn(argv, cwd, log):
        log.write(b"hello\n")
        process = processes.pop(0) if processes else FakeProcess()
        spawned.append((argv, cwd, process))
        return process

    def kill(process):
        (killed if killed is not None else []).append(process.pid)
        process.code = 1

    runner = TaskRunner(tmp_path / "logs", tmp_path, spawn=spawn, kill=kill, clock=Clock())
    return runner, spawned


def test_start_spawns_the_catalog_command_and_logs_it(tmp_path):
    runner, spawned = _runner(tmp_path)
    run = runner.start("health", {})
    ((argv, cwd, _),) = spawned
    assert argv == [sys.executable, "-m", "ibkr_trader.cli", "health"]
    assert cwd == tmp_path
    assert run.status == "running"
    log = run.log_path.read_text()
    assert log.startswith(f"$ {sys.executable} -m ibkr_trader.cli health\n")
    assert "hello" in log


def test_an_unknown_task_or_bad_value_spawns_nothing(tmp_path):
    runner, spawned = _runner(tmp_path)
    with pytest.raises(TaskError, match="no task"):
        runner.start("rm-everything", {})
    with pytest.raises(TaskError):
        runner.start("run-job", {"job": "paper"})
    assert spawned == []


def test_a_second_task_is_refused_while_one_runs(tmp_path):
    first = FakeProcess()
    runner, spawned = _runner(tmp_path, processes=[first, FakeProcess()])
    runner.start("health", {})
    with pytest.raises(TaskBusy, match="Scheduler health is still running"):
        runner.start("db-check", {})
    first.code = 0
    second = runner.start("db-check", {})
    assert len(spawned) == 2
    assert [r.id for r in runner.runs()] == [second.id, 1]


def test_a_finished_run_reports_its_exit(tmp_path):
    process = FakeProcess()
    runner, _ = _runner(tmp_path, processes=[process])
    run = runner.start("health", {})
    process.code = 1
    (listed,) = runner.runs()
    assert listed.status == "failed"
    assert listed.exit_code == 1
    assert listed.finished is not None
    payload = listed.to_json()
    assert payload["status"] == "failed" and payload["finished"]
    process.code = 0  # recorded once; a later poll does not rewrite history
    assert runner.get(run.id).status == "failed"


def test_a_task_run_records_its_exit_once_and_reports_it(tmp_path):
    started = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    process = FakeProcess()
    run = TaskRun(7, "health", "Scheduler health", ["a", "b"], tmp_path / "x.log", started, process)
    run.refresh(started + timedelta(seconds=1))
    assert run.status == "running" and run.finished is None
    process.code = 0
    finished = started + timedelta(seconds=5)
    run.refresh(finished)
    assert (run.status, run.exit_code, run.finished, run.process) == (
        "succeeded",
        0,
        finished,
        None,
    )
    process.code = 1
    run.refresh(finished + timedelta(seconds=5))  # no process left: nothing rewritten
    assert run.exit_code == 0
    assert run.to_json() == {
        "id": 7,
        "task_id": "health",
        "label": "Scheduler health",
        "command": "a b",
        "status": "succeeded",
        "exit_code": 0,
        "started": started.isoformat(),
        "finished": finished.isoformat(),
        "log": str(tmp_path / "x.log"),
    }
    cancelled = TaskRun(8, "health", "h", [], tmp_path / "y.log", started, None, 1, finished, True)
    assert cancelled.status == "cancelled"
    assert TaskRun(9, "health", "h", [], tmp_path / "z.log", started).to_json()["finished"] is None


def test_success_is_exit_zero(tmp_path):
    process = FakeProcess()
    runner, _ = _runner(tmp_path, processes=[process])
    run = runner.start("health", {})
    process.code = 0
    assert runner.get(run.id).status == "succeeded"


def test_a_program_that_is_not_installed_is_a_failed_run_not_a_crash(tmp_path):
    def spawn(argv, cwd, log):
        raise FileNotFoundError("docker")

    runner = TaskRunner(tmp_path / "logs", tmp_path, spawn=spawn, clock=Clock())
    run = runner.start("start-scheduler", {})
    assert run.status == "failed"
    assert run.exit_code == 127
    assert "cannot start: docker" in run.log_path.read_text()
    runner.start("health", {})  # and it does not hold the one-at-a-time slot


def test_read_log_returns_text_from_an_offset(tmp_path):
    runner, _ = _runner(tmp_path)
    run = runner.start("health", {})
    _, text, offset = runner.read_log(run.id)
    assert text.endswith("hello\n")
    with run.log_path.open("ab") as log:
        log.write("more ✓\n".encode())
    _, tail, end = runner.read_log(run.id, offset)
    assert tail == "more ✓\n"
    assert runner.read_log(run.id, end)[1:] == ("", end)


def test_read_log_of_a_deleted_log_is_empty(tmp_path):
    runner, _ = _runner(tmp_path)
    run = runner.start("health", {})
    run.log_path.unlink()
    assert runner.read_log(run.id, 5)[1:] == ("", 5)


def test_an_unknown_run_is_a_key_error(tmp_path):
    runner, _ = _runner(tmp_path)
    with pytest.raises(KeyError):
        runner.get(99)


def test_cancel_kills_the_process_tree_and_marks_the_run(tmp_path):
    killed: list[int] = []
    process = FakeProcess(pid=777)
    runner, _ = _runner(tmp_path, processes=[process], killed=killed)
    run = runner.start("health", {})
    cancelled = runner.cancel(run.id)
    assert killed == [777]
    assert process.waited
    assert cancelled.status == "cancelled"
    assert runner.cancel(run.id).status == "cancelled"  # a second stop is a no-op
    assert killed == [777]


def test_old_runs_and_logs_are_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "KEEP_RUNS", 2)
    monkeypatch.setattr(tasks, "KEEP_LOGS", 3)
    processes = [FakeProcess() for _ in range(5)]
    for p in processes:
        p.code = 0
    runner, _ = _runner(tmp_path, processes=list(processes))
    for _ in range(5):
        runner.start("health", {})
    assert [r.id for r in runner.runs()] == [5, 4]
    assert len(list((tmp_path / "logs").glob("*.log"))) == 3


def test_the_real_spawn_runs_an_argv_without_a_shell_and_captures_both_streams(tmp_path):
    log_path = tmp_path / "out.log"
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    with log_path.open("wb") as log:
        process = tasks._spawn([sys.executable, "-c", script], tmp_path, log)
    assert process.wait(timeout=30) == 3
    text = log_path.read_text()
    assert "out" in text and "err" in text

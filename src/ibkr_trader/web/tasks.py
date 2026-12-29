"""The Tasks page: run the project's scripts and CLI commands from the local UI.

Every runnable thing is an entry in ``CATALOG``, with a fixed command line and typed
parameters. The page never sends a command line, only a task id and parameter values, and
each value is checked against its parameter (a listed choice, a date, or a short token that
cannot start with ``-``), so nothing reaches a subprocess that the catalog did not spell out.
Commands run as argument lists, never through a shell.

**Nothing here transmits an order.** The paper-trading loop (the ``paper`` scheduler job and
the ``paper rebalance|cancel`` commands) is deliberately left out of the catalog: the UI is
advisory, and changing that is the owner's call, not a catalog edit.

One task runs at a time: the heavy ones (the monthly snapshot, a backtest, a price batch)
each take hundreds of MB and share provider rate limits, so a second click is refused while
one runs. Output streams to a log under ``logs/ui-tasks/``, which the page polls.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

PY = sys.executable
CLI = (PY, "-m", "ibkr_trader.cli")
#: A free-text value: a symbol (``^GSPC`` included), strategy name, universe file or
#: keyword. Never a leading ``-``, so a value cannot be read as an option by the command it
#: is passed to, and no path separator or shell metacharacter.
SAFE_TEXT = re.compile(r"[A-Za-z0-9^][A-Za-z0-9_.+:^=-]{0,63}")
#: Log bytes returned per poll, so one huge log cannot stall the page.
LOG_CHUNK = 256 * 1024
#: Finished runs kept on the page; their logs stay on disk, pruned to ``KEEP_LOGS``.
KEEP_RUNS = 30
KEEP_LOGS = 100

#: The `serve` jobs `run-job` may run from here: every label `scheduler.job_catalog` returns
#: except ``paper``, which places orders. tests/test_web_tasks.py holds the two in step.
SCHEDULER_JOBS = (
    "prices",
    "index_membership",
    "index_prices",
    "listings",
    "ipo_prices",
    "snapshot",
    "sentiment",
    "social",
    "finnhub_news",
    "finnhub_backfill",
    "newsapi",
    "trends",
    "fundamentals",
    "earnings_calendar",
    "macro",
    "buybacks",
    "ipo_calendar",
    "ipo_filings",
    "ipo_alerts",
    "gateway",
    "prune",
    "archive_bars",
    "archive_raw",
)
#: ``scripts/ingest-task.py``'s MODES, held in step by the same test.
INGEST_MODES = (
    "fmp-prices-batch",
    "yahoo-prices-batch",
    "fmp-price-one",
    "yahoo-fundamentals-batch",
    "alpha-vantage-batch",
    "finnhub-news-batch",
    "finnhub-news-one",
    "newsapi-batch",
    "social",
    "trends-batch",
    "trends-one",
    "fmp-fx",
    "yahoo-fx-backfill",
)
ACCOUNTS = ("tfsa", "rrsp", "fhsa", "nonreg", "lira")  # accounts.AccountType
UNIVERSE_FILES = ("tickers-etfs.txt", "tickers.txt")
#: Metric keys `backtest compare --sort-by` ranks on (keys of a run's metrics JSON).
SORT_METRICS = ("sharpe", "sortino", "cagr", "calmar", "total_return", "max_drawdown")
DAY_SPANS = ("0", "7", "14", "30", "90")


class TaskError(ValueError):
    """A request the catalog refuses: unknown task, bad parameter value."""


class TaskBusy(RuntimeError):
    """Another task is still running."""


@dataclass(frozen=True)
class Param:
    """One value the page asks for. ``flag`` empty means a positional argument."""

    name: str
    label: str
    kind: Literal["choice", "text", "date"] = "choice"
    flag: str = ""
    choices: tuple[str, ...] = ()
    default: str = ""
    required: bool = True
    help: str = ""

    def argv(self, raw: str | None) -> list[str]:
        """This parameter's arguments for ``raw`` (the default when absent), or TaskError."""
        value = (self.default if raw is None else raw).strip()
        if not value:
            if self.required:
                raise TaskError(f"{self.label} is required")
            return []
        if self.kind == "choice" and value not in self.choices:
            raise TaskError(f"{self.label} must be one of {', '.join(self.choices)}")
        if self.kind == "date":
            try:
                date.fromisoformat(value)
            except ValueError:
                raise TaskError(f"{self.label} must be a YYYY-MM-DD date") from None
        if self.kind == "text" and not SAFE_TEXT.fullmatch(value):
            raise TaskError(
                f"{self.label} must be letters, digits and _.+:^=- (no leading -), "
                "at most 64 characters"
            )
        return [self.flag, value] if self.flag else [value]


@dataclass(frozen=True)
class TaskSpec:
    """One runnable entry: a fixed command line, then its parameters in order."""

    id: str
    group: str
    label: str
    description: str
    argv: tuple[str, ...]
    params: tuple[Param, ...] = ()

    def command(self, values: Mapping[str, str]) -> list[str]:
        unknown = set(values) - {p.name for p in self.params}
        if unknown:
            raise TaskError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
        args = [*self.argv]
        for param in self.params:
            args += param.argv(values.get(param.name))
        return args

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "group": self.group,
            "label": self.label,
            "description": self.description,
            "params": [
                {
                    "name": p.name,
                    "label": p.label,
                    "kind": p.kind,
                    "choices": list(p.choices),
                    "default": p.default,
                    "required": p.required,
                    "help": p.help,
                }
                for p in self.params
            ],
        }


def _script(name: str) -> tuple[str, ...]:
    return (PY, f"scripts/{name}")


def _account(default: str = "tfsa") -> Param:
    return Param("account", "Account", flag="--account", choices=ACCOUNTS, default=default)


CATALOG: tuple[TaskSpec, ...] = (
    TaskSpec(
        "health",
        "Scheduler",
        "Scheduler health",
        "What each `serve` job last did; exits 1 on a failing, stale or never-run job.",
        (*CLI, "health"),
    ),
    TaskSpec(
        "start-scheduler",
        "Scheduler",
        "Start / rebuild the scheduler container",
        "docker compose up -d --build app: the `serve` collector that runs every job below on "
        "its cadence, the monthly snapshot included. Starts IB Gateway too where paper "
        "trading is on.",
        # No `--profile app`: it would leave ib-gateway out (docker-compose.yml, `app`).
        ("docker", "compose", "up", "-d", "--build", "app"),
    ),
    TaskSpec(
        "run-job",
        "Scheduler",
        "Run one scheduler job now",
        "The job `serve` would run, once, in a fresh process. Not the paper-trading loop.",
        (*CLI, "run-job"),
        (Param("job", "Job", choices=SCHEDULER_JOBS, default="prices"),),
    ),
    TaskSpec(
        "snapshot-monthly",
        "Snapshot",
        "Snapshot: Run Monthly",
        "Postgres up, migrations, FMP + Yahoo price batches, ticker aggregation, then "
        "`snapshot run --all`. The Questrade page plans from this.",
        _script("snapshot-monthly.py"),
        (
            Param(
                "scope",
                "Scope",
                choices=("--full", "--skip-ingest", "--dry-run"),
                default="--full",
                help="--skip-ingest re-runs the snapshot only; --dry-run prints the plan",
            ),
        ),
    ),
    TaskSpec(
        "snapshot-report",
        "Snapshot",
        "Snapshot: forward report",
        "Matured forward returns after costs, versus XEQT.",
        (*CLI, "snapshot", "report"),
        (
            Param(
                "horizon",
                "Horizon (months)",
                flag="--horizon-months",
                choices=("1", "3", "6", "12"),
                default="1",
            ),
        ),
    ),
    TaskSpec(
        "ingest",
        "Ingest",
        "Ingest: run source",
        "One ingestion source (scripts/ingest-task.py). The `-one` and FX modes take a value.",
        _script("ingest-task.py"),
        (
            Param("mode", "Source", choices=INGEST_MODES, default="fmp-prices-batch"),
            Param(
                "arg",
                "Value",
                kind="text",
                flag="--arg",
                required=False,
                help="symbol, keyword or FX pair for the single-item modes",
            ),
        ),
    ),
    TaskSpec(
        "aggregate-tickers",
        "Ingest",
        "Aggregate tickers",
        "Rebuild tickers.txt (the backtest universe) from the per-connector ingest lists.",
        _script("aggregate-tickers.py"),
    ),
    TaskSpec(
        "check-data",
        "Ingest",
        "Validate price data",
        "Check recent bars of a universe file against the price schemas; repairs nothing.",
        (*CLI, "check-data"),
        (
            Param(
                "universe",
                "Universe file",
                flag="--universe-file",
                choices=UNIVERSE_FILES,
                default="tickers-etfs.txt",
            ),
        ),
    ),
    TaskSpec(
        "backtest-run",
        "Backtest",
        "Backtest: run",
        "Simulate one allocator over one universe and record it (scripts/backtest-task.py).",
        (*_script("backtest-task.py"), "run"),
        (
            Param("strategy", "Strategy", kind="text", flag="--strategy", default="ml_lt_ridge"),
            _account(),
            Param(
                "universe",
                "Universe file",
                flag="--universe-file",
                choices=UNIVERSE_FILES,
                default="tickers-etfs.txt",
            ),
            Param("start", "Bar-load start", kind="date", flag="--start", default="2008-06-02"),
            Param(
                "eval_start",
                "First decision",
                kind="date",
                flag="--eval-start",
                default="2010-01-04",
            ),
            Param("end", "End", kind="date", flag="--end", default="2030-01-01"),
        ),
    ),
    TaskSpec(
        "backtest-oos",
        "Backtest",
        "Backtest: OOS (honest per-fold)",
        "Walk-forward out-of-sample evaluation over fixed windows.",
        (*_script("backtest-task.py"), "oos"),
        (_account(), Param("end", "End", kind="date", flag="--end", default="2030-01-01")),
    ),
    TaskSpec(
        "backtest-compare",
        "Backtest",
        "Backtest: leaderboard",
        "Rank the recorded backtest runs by one metric, best first, into the log.",
        (*CLI, "backtest", "compare"),
        (
            Param("sort_by", "Rank by", flag="--sort-by", choices=SORT_METRICS, default="sharpe"),
            Param(
                "strategy",
                "Strategy",
                kind="text",
                flag="--strategy",
                required=False,
                help="one strategy only (blank: all)",
            ),
        ),
    ),
    TaskSpec(
        "train-run",
        "Model",
        "Model: train",
        "Build the dataset, walk-forward validate and write a versioned artifact under "
        "models/ml_lt/ (needs the [ml] extra). Labels stop 12 months before the end.",
        (*CLI, "train", "run"),
        (
            Param("start", "Window start", kind="date", flag="--start", default="2015-01-01"),
            Param("end", "Window end", kind="date", flag="--end"),
        ),
    ),
    TaskSpec(
        "train-report",
        "Model",
        "Model: latest artifact",
        "The latest trained model's metadata and walk-forward ICs.",
        (*CLI, "train", "report"),
    ),
    TaskSpec(
        "report",
        "Reports",
        "Report: build view",
        "Writes HTML under reports/ (see the Reports tab); summary prints to the log; models "
        "serves the MLflow browser until stopped.",
        _script("report-task.py"),
        (
            Param(
                "view",
                "View",
                choices=("results", "factor", "summary", "models"),
                default="results",
            ),
        ),
    ),
    TaskSpec(
        "report-lab",
        "Reports",
        "Report: strategy lab",
        "Re-simulate the strategy line-up over recent windows (minutes) and chart it.",
        (*_script("report-task.py"), "lab"),
        (
            Param("universe", "Universe", kind="text", flag="--universe", default="sp500"),
            _account(),
        ),
    ),
    TaskSpec(
        "events",
        "Data",
        "Market events",
        "Stored earnings, dividends, splits, FOMC / Bank of Canada / data releases and IPOs.",
        (*CLI, "events"),
        (
            Param("days", "Days ahead", flag="--days", choices=DAY_SPANS[1:], default="14"),
            Param("back", "Days back", flag="--back", choices=DAY_SPANS, default="0"),
        ),
    ),
    TaskSpec(
        "score-sentiment",
        "Data",
        "Sentiment: score pending",
        "Score every unscored news/social row with the configured model.",
        (*CLI, "score-sentiment"),
    ),
    TaskSpec(
        "sentiment-download",
        "Data",
        "Sentiment: download FinBERT",
        "Cache ProsusAI/finbert in the local Hugging Face cache.",
        (*CLI, "sentiment", "download"),
    ),
    TaskSpec(
        "sentiment-rescore",
        "Data",
        "Sentiment: re-score",
        "Re-score stored rows not already produced by the chosen model.",
        (*CLI, "sentiment", "rescore"),
        (Param("model", "Model", flag="--model", choices=("finbert", "vader"), default="finbert"),),
    ),
    TaskSpec(
        "archive-status",
        "Archive",
        "Archive: objects",
        "Archived data objects and their sizes.",
        (*CLI, "archive", "status"),
    ),
    TaskSpec(
        "archive-catalog",
        "Archive",
        "Archive: catalog",
        "Per archived dataset: natural key, row count and span.",
        (*CLI, "archive", "catalog"),
    ),
    TaskSpec(
        "archive-restore-bars",
        "Archive",
        "Archive: restore bars",
        "Copy archived bars for a window back into Postgres.",
        (*CLI, "archive", "restore-bars"),
        (
            Param("start", "Start", kind="date", flag="--start"),
            Param("end", "End", kind="date", flag="--end"),
        ),
    ),
    TaskSpec(
        "archive-restore-raw",
        "Archive",
        "Archive: restore raw payloads",
        "Copy archived raw news/social payloads for a window back into Postgres.",
        (*CLI, "archive", "restore-raw"),
        (
            Param("start", "Start", kind="date", flag="--start"),
            Param("end", "End", kind="date", flag="--end"),
        ),
    ),
    TaskSpec(
        "db-check",
        "Database",
        "Migrations: check",
        "Exit 0 at head, 1 behind, 2 when the database is not up. Applies nothing.",
        (*_script("db-upgrade.py"), "--check"),
    ),
    TaskSpec(
        "db-upgrade",
        "Database",
        "Migrations: apply",
        "alembic upgrade head against the local database.",
        _script("db-upgrade.py"),
    ),
    TaskSpec(
        "ibkr-check",
        "Brokers",
        "IBKR: gateway check",
        "Read-only: server time, accounts, paper summary, one delayed quote.",
        (*CLI, "ibkr-check"),
    ),
    TaskSpec(
        "questrade-check",
        "Brokers",
        "Questrade: account check",
        "Each account's equity and spendable cash. Read-only.",
        (*_script("questrade-task.py"), "check"),
    ),
    TaskSpec(
        "notify-test",
        "Brokers",
        "Send a test alert",
        "One alert through devkit's sender, to confirm it reaches your phone and PC.",
        (*CLI, "notify-test"),
    ),
    TaskSpec(
        "start-gateway",
        "Brokers",
        "IBKR: start the gateway container",
        "docker compose --profile ibkr up -d: IB Gateway (needs TWS_USERID/PASSWORD in .env).",
        ("docker", "compose", "--profile", "ibkr", "up", "-d"),
    ),
    TaskSpec(
        "vnc-viewer",
        "Brokers",
        "IBKR: open the gateway's screen",
        "TigerVNC onto the ib-gateway container, for a 2FA prompt or a stuck login.",
        _script("vnc-viewer.py"),
    ),
    TaskSpec(
        "db-revision",
        "Database",
        "Migrations: autogenerate",
        "Diff db/models.py against the running database into a new revision under "
        "migrations/. Writes a file only; read it before committing.",
        _script("db-revision.py"),
        (
            Param(
                "message",
                "Message",
                kind="text",
                flag="-m",
                help="short_name_with_underscores",
            ),
        ),
    ),
    TaskSpec(
        "docker-down",
        "Maintenance",
        "Docker: stop every container",
        "Every compose profile, volumes kept. Stops the database this page reads too.",
        _script("docker-down.py"),
    ),
    TaskSpec(
        "docker-prune",
        "Maintenance",
        "Docker: prune images and build cache",
        "Volume-safe prune plus pip cache; skips the WSL disk compaction.",
        (*_script("docker-prune.py"), "--no-compact"),
    ),
    TaskSpec(
        "docker-prune-full",
        "Maintenance",
        "Docker: prune and compact the WSL disk",
        "As above, then quits Docker Desktop, compacts the VHDX (elevated shell for the full "
        "reclaim) and restarts Docker and the database.",
        _script("docker-prune.py"),
    ),
    TaskSpec(
        "e2e",
        "Maintenance",
        "Local end-to-end tests",
        "The tests marked `local`, against the db container; junit in logs/e2e-junit.xml.",
        _script("e2e.py"),
    ),
)
TASKS: dict[str, TaskSpec] = {spec.id: spec for spec in CATALOG}


@dataclass
class TaskRun:
    """One launch. ``process`` is None once its exit is recorded."""

    id: int
    task_id: str
    label: str
    argv: list[str]
    log_path: Path
    started: datetime
    process: Any = None
    exit_code: int | None = None
    finished: datetime | None = None
    cancelled: bool = False

    def refresh(self, now: datetime) -> None:
        if self.process is None:
            return
        code = self.process.poll()
        if code is not None:
            self.exit_code, self.finished, self.process = code, now, None

    @property
    def status(self) -> str:
        if self.finished is None:
            return "running"
        if self.cancelled:
            return "cancelled"
        return "succeeded" if self.exit_code == 0 else "failed"

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "label": self.label,
            "command": " ".join(self.argv),
            "status": self.status,
            "exit_code": self.exit_code,
            "started": self.started.isoformat(),
            "finished": self.finished.isoformat() if self.finished else None,
            "log": str(self.log_path),
        }


def _kill_tree(process: Any) -> None:
    """Stop a run and what it spawned: the scripts start their own subprocesses."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        os.killpg(process.pid, signal.SIGTERM)


def _spawn(argv: list[str], cwd: Path, log: Any) -> Any:
    """Start ``argv`` in its own process group, so a cancel can stop its children too."""
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    extra: dict[str, Any]
    if sys.platform == "win32":
        extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        extra = {"start_new_session": True}
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        **extra,
    )


@dataclass
class TaskRunner:
    """Launches catalog tasks one at a time and keeps their recent history in memory."""

    log_dir: Path
    cwd: Path
    spawn: Callable[[list[str], Path, Any], Any] = _spawn
    kill: Callable[[Any], None] = _kill_tree
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC)
    _runs: list[TaskRun] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _refresh(self) -> None:
        now = self.clock()
        for run in self._runs:
            run.refresh(now)

    def start(self, task_id: str, values: Mapping[str, str]) -> TaskRun:
        spec = TASKS.get(task_id)
        if spec is None:
            raise TaskError(f"no task {task_id!r}")
        argv = spec.command(values)
        with self._lock:
            self._refresh()
            busy = next((r for r in self._runs if r.status == "running"), None)
            if busy is not None:
                raise TaskBusy(f"{busy.label} is still running (run {busy.id})")
            started = self.clock()
            run_id = (self._runs[0].id + 1) if self._runs else 1
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / f"{started:%Y%m%dT%H%M%S}-{run_id}-{task_id}.log"
            with log_path.open("wb") as log:
                log.write(f"$ {' '.join(argv)}\n".encode())
                log.flush()
                try:
                    process = self.spawn(argv, self.cwd, log)
                except OSError as exc:  # the program is not installed (docker, say)
                    log.write(f"cannot start: {exc}\n".encode())
                    process = None
            run = TaskRun(run_id, task_id, spec.label, argv, log_path, started, process)
            if process is None:
                run.exit_code, run.finished = 127, started
            self._runs.insert(0, run)
            del self._runs[KEEP_RUNS:]
            self._prune_logs()
            return run

    def _prune_logs(self) -> None:
        logs = sorted(self.log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in logs[KEEP_LOGS:]:
            old.unlink(missing_ok=True)

    def runs(self) -> list[TaskRun]:
        with self._lock:
            self._refresh()
            return list(self._runs)

    def get(self, run_id: int) -> TaskRun:
        with self._lock:
            self._refresh()
            for run in self._runs:
                if run.id == run_id:
                    return run
        raise KeyError(run_id)

    def read_log(self, run_id: int, offset: int = 0) -> tuple[TaskRun, str, int]:
        """The run, its log text from byte ``offset`` (at most ``LOG_CHUNK``), next offset."""
        run = self.get(run_id)
        try:
            with run.log_path.open("rb") as log:
                log.seek(max(offset, 0))
                chunk = log.read(LOG_CHUNK)
        except FileNotFoundError:
            return run, "", offset
        return run, chunk.decode("utf-8", errors="replace"), max(offset, 0) + len(chunk)

    def cancel(self, run_id: int) -> TaskRun:
        run = self.get(run_id)
        with self._lock:
            if run.process is not None:
                run.cancelled = True
                self.kill(run.process)
                try:
                    run.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass  # refresh() records the exit whenever it lands
                run.refresh(self.clock())
        return run

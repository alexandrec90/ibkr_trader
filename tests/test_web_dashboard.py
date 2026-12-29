"""The local UI as a served dashboard: end to end over real HTTP, and within budget.

`.devkit.toml` sets `[dashboard] enabled = true`, so `.claude/rules/dashboards.md` asks for
both kinds of test. The app runs under a real uvicorn server on a loopback port, over a
file-backed SQLite database. The "worker" is a stand-in for the scheduler that writes what
the pages read: it holds a write transaction open while the pages are requested, so the
perf test times page loads *during* the worker's computation, not over a warm, idle
database. Needs the [ui] extra, which CI installs.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ibkr_trader.db.models import BacktestRun, Base
from ibkr_trader.web.app import AppConfig, create_app
from ibkr_trader.web.tasks import TaskRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "hooks"))
import dashboard_tests

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Every GET the UI's pages make on load (frontend/src/pages), plus the page itself.
PAGE_LOAD = (
    "/",
    "/api/runs",
    "/api/model",
    "/api/shadow",
    "/api/paper",
    "/api/plan",
    "/api/portfolio",
    "/api/reports",
    "/api/tasks",
)


def _run(run_id: int) -> BacktestRun:
    return BacktestRun(
        id=run_id,
        strategy="core",
        params={"account": "tfsa", "benchmark": "XEQT"},
        start=datetime(2010, 1, 4, tzinfo=UTC),
        end=datetime(2010, 1, 5, tzinfo=UTC),
        metrics={"equity_curve": [["2010-01-04", 5.0], ["2010-01-05", 6.0]]},
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
    )


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    # A file, not `sqlite://`: the server's threads and the worker each open their own
    # connection, as they would against Postgres.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'ui.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def served(engine: Engine, tmp_path: Path) -> Iterator[str]:
    """The UI under a real uvicorn server; yields its base URL."""
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text(
        "<!doctype html><title>ibkr-trader UI</title><div id=root></div>", encoding="utf-8"
    )

    @contextmanager
    def open_session() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app = create_app(
        AppConfig(
            session_factory=open_session,
            models_dir=tmp_path / "models",
            reports_dir=tmp_path / "reports",
            static_dir=static,
            today=lambda: date(2026, 10, 26),
            task_runner=TaskRunner(tmp_path / "task-logs", tmp_path),
        )
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started or not thread.is_alive():
                break
            threading.Event().wait(0.01)
        assert server.started, "the UI server did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


@contextmanager
def worker_mid_computation(engine: Engine) -> Iterator[None]:
    """A stand-in scheduler job, held open: rows written and flushed, not yet committed."""
    flushed = threading.Event()
    release = threading.Event()

    def work() -> None:
        with Session(engine) as session:
            session.add_all(_run(run_id) for run_id in range(100, 140))
            session.flush()
            flushed.set()
            release.wait(timeout=60)
            session.commit()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    assert flushed.wait(timeout=10), "the stand-in worker never started writing"
    try:
        yield
    finally:
        release.set()
        thread.join(timeout=10)


def _get(url: str) -> tuple[int, str, str]:
    with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - loopback test server
        return response.status, response.headers.get("content-type", ""), response.read().decode()


@pytest.mark.dashboard_e2e
def test_the_dashboard_serves_its_page_and_data_before_and_after_the_worker(engine, served):
    status, kind, body = _get(served + "/")
    assert status == 200
    assert kind.startswith("text/html")
    assert "ibkr-trader UI" in body

    # Opened before any worker has written: every page's data answers, empty.
    assert json.loads(_get(served + "/api/runs")[2]) == []
    assert json.loads(_get(served + "/api/paper")[2]) == {"orders": []}
    assert json.loads(_get(served + "/api/plan")[2]) == {"plan": None, "strategies": []}

    # Mid-computation the page still shows the last committed state, not a half-written one.
    with worker_mid_computation(engine):
        assert json.loads(_get(served + "/api/runs")[2]) == []

    runs = json.loads(_get(served + "/api/runs")[2])
    assert len(runs) == 40
    (curve,) = json.loads(_get(served + "/api/curves?ids=100")[2])
    assert [point[1] for point in curve["points"]] == [100.0, 120.0]


@pytest.mark.dashboard_perf
def test_every_page_load_request_answers_within_budget_while_the_worker_runs(engine, served):
    with Session(engine) as session:
        session.add(_run(1))
        session.commit()
    budget = dashboard_tests.budget_seconds(REPO_ROOT)

    with worker_mid_computation(engine):
        slow = [dashboard_tests.too_slow(served + path, budget) for path in PAGE_LOAD]

    slow = [said for said in slow if said]

    assert not slow, "\n".join(slow)

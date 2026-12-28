"""Writes the log that the real `gateway` and `paper` jobs leave when they run side by side.

For `failing-paper-not-read-as-lost-session.toml`. Each pair starts at one instant, as `serve`
starts them, under the scheduler's own guard and with `ib_async`. They talk to a server on this
machine that answers the API's opening exchange and holds no account, so nothing is traded; the
database is an empty file of its own. Its argument is the folder for `pairs.log`, in the format
of `docker logs --timestamps`. It runs on the project's own interpreter.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAPER, PROBE = 1, 99
GOOD, WRONG = "DU1234567", "U7654321"
# Each request the jobs open a session with, and the reply that ends it.
REPLIES = {
    "5": "53|1",
    "6": "54|1|{account}",
    "7": "55|1|{id}",
    "16": "53|1",
    "61": "62|1",
    "76": "74|1|{id}",
    "99": "102",
}
# A Monday in market hours, late in the month: `paper` only reads its orders then.
MARKET = datetime(2026, 12, 28, 20, 45, tzinfo=UTC)
# The job that closes first, and what fails: nothing, the database, or the account.
FAILING = [(PAPER, "database"), (PAPER, "account"), (PROBE, "database"), (PROBE, "account")]
PAIRS = [(PAPER, ""), (PROBE, ""), *FAILING, *FAILING, *FAILING[:2]]
# How long one session of a pair waits for the other to open.
TURN_SECONDS = 8.0


def frame(text: str) -> bytes:
    """A message of the API: its length, then its fields, each ended by a null."""
    raw = (text.replace("|", "\0") + "\0").encode()
    return struct.pack(">I", len(raw)) + raw


def reply(fields: list[str], account: str) -> bytes:
    """The gateway's answer to one request."""
    if fields[0] == "71":  # the client named itself: the next order ID, and the accounts
        return frame("9|1|1") + frame(f"15|1|{account}")
    if fields[0] not in REPLIES:
        return b""
    request_id = fields[2] if len(fields) > 2 else ""
    return frame(REPLIES[fields[0]].format(account=account, id=request_id))


class Pair:
    """Two sessions held open at once, `first` closing first, however late a busy PC runs one."""

    def __init__(self, first: int) -> None:
        self._first = first
        self._both_open = threading.Barrier(2)
        self._first_closed = threading.Event()

    def wait_turn(self, client: int) -> None:
        """Return when this client may be answered. Where the other never comes, answer it
        anyway, within the jobs' own 15 s timeout: the check then counts a pair too few."""
        with contextlib.suppress(threading.BrokenBarrierError):
            self._both_open.wait(timeout=TURN_SECONDS)
        if client != self._first:
            self._first_closed.wait(timeout=TURN_SECONDS / 2)
        time.sleep(0.2)

    def closed(self, client: int) -> None:
        if client == self._first:
            self._first_closed.set()


class Gateway:
    """The API server. `account` is what it is logged into, `pair` the sessions it expects."""

    def __init__(self) -> None:
        self.account = GOOD
        self.pair: Pair | None = None
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def expect_pair(self, first: int, account: str) -> None:
        self.pair = Pair(first)
        self.account = account

    def _accept(self) -> None:
        while True:
            threading.Thread(target=self._serve, args=self._listener.accept(), daemon=True).start()

    def _serve(self, conn: socket.socket, _address: object) -> None:
        pair, client = self.pair, 0
        try:
            with conn, conn.makefile("rb") as stream:
                for message in messages(stream):
                    fields = message.split("\0")
                    if message.startswith("v"):
                        conn.sendall(frame("176|20261228 15:45:00 EST"))
                        continue
                    if fields[0] == "71" and pair:
                        client = int(fields[2])
                        pair.wait_turn(client)
                    conn.sendall(reply(fields[:-1], self.account))
        finally:
            if pair:
                pair.closed(client)


def messages(stream: Any) -> Iterator[str]:
    """Each message a client sends, until it closes the connection."""
    if stream.read(4) != b"API\0":
        return
    while len(size := stream.read(4)) == 4:
        yield stream.read(struct.unpack(">I", size)[0]).decode()


class DockerFormat(logging.Formatter):
    """A record as `docker logs --timestamps` prints it: every line stamped."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")
        return "\n".join(f"{stamp} {line}" for line in super().format(record).split("\n"))


def configure(folder: Path) -> None:
    """The jobs' settings, over whatever `.env` holds: no alert goes out, no real database."""
    os.environ.update(
        ENVIRONMENT="paper",
        IBKR_HOST="ib-gateway",
        IBKR_PORT="4004",
        IBKR_CLIENT_ID=str(PAPER),
        GATEWAY_CHECK_CLIENT_ID=str(PROBE),
        IBKR_PAPER_ACCOUNT=GOOD,
        IBKR_ACCOUNT="",
        PAPER_TRADING_ENABLED="true",
        GATEWAY_WATCH_ENABLED="true",
        GATEWAY_ALERT_AFTER_FAILURES="9999",
        DATABASE_URL="sqlite:///" + (folder / "pairs.db").as_posix(),
    )


def point_at(port: int) -> None:
    """Resolve the gateway's compose name to the server here."""
    lookup = socket.getaddrinfo

    def resolved(host: Any, asked: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "ib-gateway":
            host, asked = "127.0.0.1", port
        return lookup(host, asked, *args, **kwargs)

    socket.getaddrinfo = resolved


def run_together(jobs: dict[str, Callable[[], object]]) -> None:
    """Start the jobs at one instant, as `serve` does, and return once all have ended."""
    from apscheduler.events import EVENT_JOB_SUBMITTED
    from apscheduler.schedulers.background import BackgroundScheduler

    pair = BackgroundScheduler(timezone="UTC")
    submitted = threading.Semaphore(0)
    pair.add_listener(lambda _event: submitted.release(), EVENT_JOB_SUBMITTED)
    at = datetime.fromtimestamp(time.time() + 0.2, UTC)
    for label, job in jobs.items():
        # No grace time: by default a job that a busy PC starts a second late is dropped.
        pair.add_job(job, "date", run_date=at, id=label, misfire_grace_time=None)
    pair.start()
    started = [submitted.acquire(timeout=30) for _ in jobs]
    pair.shutdown(wait=True)  # waits for the submitted jobs to end, and drops any other
    if not all(started):
        raise SystemExit("the scheduler did not start every job within 30 s")


def run_pairs(folder: Path, gateway: Gateway) -> None:
    # Imported here: the settings are read from the environment as these load. `ib_async`
    # comes first, as in `serve`, where the probe has run long before `paper` does.
    import ib_async  # noqa: F401

    from ibkr_trader import paper, scheduler
    from ibkr_trader.config import get_settings
    from ibkr_trader.db.models import Base
    from ibkr_trader.db.session import get_engine

    settings = get_settings()
    if not settings.database_url.startswith("sqlite") or paper.in_rebalance_window(MARKET):
        raise SystemExit("these jobs would not be kept to their own database and orders")
    jobs = {
        "gateway": scheduler.gateway_watch_job(settings),
        "paper": paper.paper_trading_job(settings, clock=lambda: MARKET),
    }
    for first, failing in PAIRS:
        gateway.expect_pair(first, WRONG if failing == "account" else GOOD)
        Base.metadata.drop_all(get_engine())
        if failing != "database":
            Base.metadata.create_all(get_engine())
        run_together(
            {
                label: scheduler._guard(job, label, artifact_path=str(folder / "health.json"))
                for label, job in jobs.items()
            }
        )


def main(argv: list[str]) -> int:
    folder = Path(argv[0])
    configure(folder)
    gateway = Gateway()
    point_at(gateway.port)
    handler = logging.FileHandler(folder / "pairs.log", mode="w", encoding="utf-8")
    handler.setFormatter(DockerFormat(logging.BASIC_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    run_pairs(folder, gateway)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

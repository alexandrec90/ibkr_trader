"""Writes the log that the real `gateway` and `paper` jobs leave when they run side by side.

For `failing-paper-not-read-as-lost-session.toml`. Each pair starts at one instant, as `serve`
starts them, under the scheduler's own guard and with `ib_async`. They talk to a server on this
machine that answers the API's opening exchange and holds no account, so nothing is traded; the
database is an empty file of its own. Its argument is the folder for `pairs.log`, in the format
of `docker logs --timestamps`. It runs on the project's own interpreter.
"""

from __future__ import annotations

import logging
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterator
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


class Gateway:
    """The API server. `account` is what it is logged into, `slow` the client kept waiting."""

    def __init__(self) -> None:
        self.account = GOOD
        self.slow = PROBE
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            threading.Thread(target=self._serve, args=self._listener.accept(), daemon=True).start()

    def _serve(self, conn: socket.socket, _address: object) -> None:
        with conn, conn.makefile("rb") as stream:
            for message in messages(stream):
                fields = message.split("\0")
                if message.startswith("v"):
                    conn.sendall(frame("176|20261228 15:45:00 EST"))
                    continue
                if fields[0] == "71":
                    time.sleep(0.6 if int(fields[2]) == self.slow else 0.2)
                conn.sendall(reply(fields[:-1], self.account))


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


def run_pairs(folder: Path, gateway: Gateway) -> None:
    # Imported here: the settings are read from the environment as these load. `ib_async`
    # comes first, as in `serve`, where the probe has run long before `paper` does.
    import ib_async  # noqa: F401
    from apscheduler.schedulers.background import BackgroundScheduler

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
        gateway.slow = PROBE if first == PAPER else PAPER
        gateway.account = WRONG if failing == "account" else GOOD
        Base.metadata.drop_all(get_engine())
        if failing != "database":
            Base.metadata.create_all(get_engine())
        pair = BackgroundScheduler(timezone="UTC")
        at = datetime.fromtimestamp(time.time() + 0.2, UTC)
        for label, job in jobs.items():
            guarded = scheduler._guard(job, label, artifact_path=str(folder / "health.json"))
            pair.add_job(guarded, "date", run_date=at, id=label)
        pair.start()
        time.sleep(0.5)  # both have started: `shutdown` waits for them to end
        pair.shutdown(wait=True)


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

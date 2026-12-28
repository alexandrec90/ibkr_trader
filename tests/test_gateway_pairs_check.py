"""`checks/gateway_pairs.py`: the API server the real jobs open their sessions with."""

import asyncio
import importlib
import logging
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
CHECK = CHECKS / "failing-paper-not-read-as-lost-session.toml"


@pytest.fixture
def pairs(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("gateway_pairs")


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (["71", "2", "99", ""], b"\0\0\0\x069\x001\x001\0\0\0\0\x0915\x001\x00DU1\0"),
        (["7", "3", "42", "1"], b"\0\0\0\x0855\x001\x0042\0"),
        (["61", "1"], b"\0\0\0\x0562\x001\0"),
        (["1234", "1"], b""),
    ],
)
def test_reply(pairs, fields, expected):
    assert pairs.reply(fields, "DU1") == expected


def test_a_real_client_completes_a_session_with_it(pairs):
    from ibkr_trader.gateway_watch import _managed_accounts

    gateway = pairs.Gateway()
    accounts = asyncio.run(_managed_accounts("127.0.0.1", gateway.port, pairs.PAPER, 5))
    assert accounts == [pairs.GOOD]


@pytest.mark.parametrize("late", ["first", "second"])
def test_a_pair_overlaps_and_closes_in_order_however_late_one_starts(pairs, late):
    from ibkr_trader.gateway_watch import _managed_accounts

    gateway = pairs.Gateway()
    gateway.expect_pair(pairs.PAPER, pairs.WRONG)
    clients = {"first": pairs.PAPER, "second": pairs.PROBE}
    spans = {}

    def session(name):
        if name == late:
            time.sleep(0.9)  # a busy PC: longer than the server keeps either client waiting
        began = time.monotonic()
        accounts = asyncio.run(_managed_accounts("127.0.0.1", gateway.port, clients[name], 10))
        spans[name] = (began, time.monotonic(), accounts)

    with ThreadPoolExecutor() as pool:
        list(pool.map(session, clients))
    first, second = spans["first"], spans["second"]
    assert first[2] == second[2] == [pairs.WRONG]
    assert second[0] < first[1] < second[1]


def test_both_jobs_run_when_the_scheduler_wakes_late(pairs, monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler

    process = BackgroundScheduler._process_jobs

    def late(self):
        time.sleep(1.5)  # past APScheduler's default grace of one second
        return process(self)

    monkeypatch.setattr(BackgroundScheduler, "_process_jobs", late)
    ran = []
    pairs.run_together({"gateway": lambda: ran.append(1), "paper": lambda: ran.append(2)})
    assert sorted(ran) == [1, 2]


def test_every_line_of_a_record_is_stamped(pairs):
    record = logging.LogRecord("a", logging.INFO, "", 0, "one\ntwo", None, None)
    lines = pairs.DockerFormat("%(message)s").format(record).splitlines()
    assert [line[30:] for line in lines] == [" one", " two"]
    assert all(line[10] == "T" and line[29] == "Z" for line in lines)


def test_the_check_needs_every_pair(pairs):
    declared = tomllib.loads(CHECK.read_text(encoding="utf-8"))
    assert declared["measure"]["side_by_side"]["min"] == len(pairs.PAIRS)

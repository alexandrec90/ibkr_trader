"""`checks/gateway_pairs.py`: the API server the real jobs open their sessions with."""

import asyncio
import importlib
import logging
import tomllib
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


def test_every_line_of_a_record_is_stamped(pairs):
    record = logging.LogRecord("a", logging.INFO, "", 0, "one\ntwo", None, None)
    lines = pairs.DockerFormat("%(message)s").format(record).splitlines()
    assert [line[30:] for line in lines] == [" one", " two"]
    assert all(line[10] == "T" and line[29] == "Z" for line in lines)


def test_the_check_needs_every_pair(pairs):
    declared = tomllib.loads(CHECK.read_text(encoding="utf-8"))
    assert declared["measure"]["side_by_side"]["min"] == len(pairs.PAIRS)

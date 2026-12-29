"""`checks/questrade_page.py`, the measure behind `checks/questrade-page.toml`."""

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest

from ibkr_trader.advisory.targets import FIRST_CHOICE

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "questrade_page.py"
spec = importlib.util.spec_from_file_location("questrade_page_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def _account(orders: list[dict], **extra) -> dict:
    return {
        "available": {"USD": 100_000.0, "CAD": 200.0},
        "usdcad": 1.4,
        "orders": orders,
        "open_orders": [],
        "notes": [],
        **extra,
    }


def _order(side: str, symbol: str, currency: str, notional: float) -> dict:
    return {"side": side, "symbol": symbol, "currency": currency, "notional": notional}


def test_the_plan_the_owner_complained_about_fails():
    notes = [f"S{i} not opened: no CAD cash; convert currency to fund it" for i in range(15)]
    said = check.judge_plan({"accounts": [_account([], notes=notes)]})
    assert said["usd_accounts_without_a_usd_buy"] == 1
    assert said["most_convert_lines_in_one_account"] == 15
    assert said["sells"] == 0


def test_a_buy_already_ordered_or_not_payable_is_counted():
    orders = [
        _order("Buy", "SPY", "USD", 9_000.0),
        _order("Buy", "XIC.TO", "CAD", 900.0),
        _order("Sell", "META", "USD", 5_000.0),
    ]
    working = [{"symbol": "SPY", "side": "Buy"}, {"symbol": "XIC.TO", "side": "Sell"}]
    said = check.judge_plan({"accounts": [_account(orders, open_orders=working)]})
    assert said["usd_accounts_without_a_usd_buy"] == 0
    assert said["buys_needing_a_conversion"] == 1
    assert said["buys_already_ordered"] == 1
    assert said["sells"] == 1


def test_an_account_missing_its_cash_or_a_position_is_incomplete():
    whole = {"equity_cad": 1.0, "cash": {"CAD": 0.0}, "positions": [1], "position_count": 1}
    page = {"accounts": [whole, {**whole, "position_count": 2}], "income": {"months": [1] * 13}}
    assert check.judge_portfolio(page) == {"accounts_incomplete": 1, "income_months": 13}
    assert check.judge_portfolio({**page, "accounts": []})["accounts_incomplete"] == 99


def test_main_prints_every_measure_the_check_bounds(monkeypatch, capsys, tmp_path):
    def build(deployed, view, *args):
        target = Path(args[-1])
        if view == "plan":
            target = target.with_suffix(".json")
            target.write_text(json.dumps({"accounts": [_account([])]}))
        else:
            target.write_text(json.dumps({"accounts": [], "income": {"months": []}}))

    monkeypatch.setattr(check, "build", build)
    assert check.main([str(REPO_ROOT), str(tmp_path)]) == 0
    out = capsys.readouterr().out
    printed = {line.split(" = ")[0] for line in out.splitlines()}
    toml = tomllib.loads((REPO_ROOT / "checks" / "questrade-page.toml").read_text(encoding="utf-8"))
    assert set(toml["measure"]) == printed
    assert "questrade_tabs = 1" in out
    assert check.STRATEGY == FIRST_CHOICE


def test_a_failed_build_stops_the_check(monkeypatch, tmp_path):
    class Done:
        returncode, stdout, stderr = 1, "", "error: no login"

    monkeypatch.setattr(check.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(SystemExit, match="no login"):
        check.build(tmp_path, "plan")

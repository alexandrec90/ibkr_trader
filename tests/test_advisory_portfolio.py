"""The Questrade page's data: positions, growth and income, over a fake transport."""

import json
from datetime import UTC, date, datetime

import pytest
from typer.testing import CliRunner

from ibkr_trader import cli
from ibkr_trader.accounts import AccountType
from ibkr_trader.advisory import portfolio, service
from ibkr_trader.advisory import questrade as qt

NOW = datetime(2026, 12, 29, 15, tzinfo=UTC)


def _balance(currency: str, cash: float, equity: float) -> dict:
    return {"currency": currency, "cash": cash, "buyingPower": cash, "totalEquity": equity}


def _line(day: str, kind: str, amount: float, description: str = "", currency: str = "USD") -> dict:
    return {
        "transactionDate": f"{day}T00:00:00.000000-05:00",
        "type": kind,
        "action": "DIV",
        "description": description,
        "currency": currency,
        "netAmount": amount,
    }


LINES = [
    _line("2022-12-29", "Deposits", 4_000.0, currency="CAD"),
    # A line a year, so the walk back does not take the gap for the account's beginning.
    *(
        _line(f"{year}-{month}-15", "Dividends", 1.0)
        for year in (2023, 2024)
        for month in ("06", "12")
    ),
    _line("2025-06-15", "Dividends", 1.0),
    _line("2026-11-10", "Dividends", 100.0),
    _line("2026-11-12", "Other", 10.0, "Securities lending int payment as of November"),
    _line("2026-12-01", "Interest", 5.0, currency="CAD"),
    _line("2026-12-20", "Deposits", 1_000.0, currency="CAD"),
    _line("2026-12-21", "Trades", -500.0),
]
ROUTES = {
    "/balances": {
        "perCurrencyBalances": [_balance("CAD", 500, 500), _balance("USD", 1_000, 8_250)],
        "combinedBalances": [_balance("CAD", 1_900, 12_050), _balance("USD", 0, 12_050 / 1.4)],
        "sodCombinedBalances": [_balance("CAD", 0, 12_000)],
    },
    "/positions": {
        "positions": [
            {
                "symbol": "MSFT",
                "symbolId": 1,
                "openQuantity": 10,
                "currentPrice": 500.0,
                "currentMarketValue": 5_000.0,
                "averageEntryPrice": 400.0,
                "totalCost": 4_000.0,
                "openPnl": 1_000.0,
                "dayPnl": 20.0,
            }
        ]
    },
    "/orders": {"orders": []},
    "symbols?ids": {
        "symbols": [{"symbol": "MSFT", "symbolId": 1, "currency": "USD", "yield": 0.84}]
    },
    "v1/accounts": {
        "accounts": [
            {"number": "12345282", "type": "TFSA", "status": "Active"},
            {"number": "999", "type": "RRSP", "status": "Closed"},
        ]
    },
}


def _client(asked: list[str] | None = None) -> qt.QuestradeClient:
    """``asked`` collects the first day of every window of statement lines read."""

    def transport(url: str, headers: dict[str, str]) -> dict:
        if "/activities" in url:
            # Each line once, in the window that holds it, as the API answers.
            query = dict(p.split("=") for p in url.split("?")[1].split("&"))
            start, end = query["startTime"][:10], query["endTime"][:10]
            if asked is not None:
                asked.append(start)
            return {"activities": [r for r in LINES if start <= r["transactionDate"][:10] <= end]}
        return next(body for fragment, body in ROUTES.items() if fragment in url)

    return qt.QuestradeClient("https://api.test/", "a", transport=transport, sleep=lambda _: None)


def test_every_account_type_says_how_its_money_comes_out():
    assert set(portfolio.ACCESS) == set(AccountType)


def test_income_kind_tells_lending_payments_from_other_lines():
    def kind(type_: str, description: str = "") -> str | None:
        return portfolio.income_kind(
            qt.QtActivity("2026-01-01", type_, "", "", description, "USD", 1.0)
        )

    assert kind("Dividends") == "dividends"
    assert kind("Interest") == "interest"
    assert kind("Fees and rebates", "Securities lending reb payment") == "lending"
    assert kind("Fees and rebates", "ADR fee") == "fees"
    assert kind("Dividend reinvestment") is None  # shares bought, not money paid
    assert kind("Deposits") is None and kind("Other", "journal") is None


def test_months_back_crosses_the_year():
    assert portfolio.months_back(date(2026, 1, 31), 1) == date(2025, 12, 1)
    assert portfolio.months_back(date(2026, 12, 29), 12) == date(2025, 12, 1)


def test_income_average_leaves_out_the_month_that_is_not_over():
    lines = [("2026-11-10", "dividends", 1_200.0), ("2026-12-02", "dividends", 999.0)]
    income = portfolio.income_summary(lines, date(2026, 12, 29))
    assert len(income["months"]) == 13
    assert income["months"][-1]["month"] == "2026-12" and income["months"][-1]["total"] == 999.0
    assert income["last_12_cad"] == 1_200.0 and income["monthly_cad"] == 100.0


def _activity(kind: str, amount: float, day: str = "2026-01-05") -> qt.QtActivity:
    return qt.QtActivity(day, kind, "", "", "", "CAD", amount)


def test_statements_add_up_and_a_missing_deposit_shows():
    lines = [
        _activity("Deposits", 1_000.0),
        _activity("Transfers", 500.0, "2025-03-01"),
        _activity("Withdrawals", -200.0),
        _activity("Trades", -900.0),
        _activity("Deposits", 0.0),  # shares moved in, without an amount
    ]
    summed = portfolio.Statements("2024-12-31").plus(lines, date(2026, 1, 31))

    assert (summed.through, summed.first) == ("2026-01-31", "2025-03-01")
    assert summed.funding == {"CAD": 1_300.0} and summed.cash == {"CAD": 400.0}
    assert summed.unpriced == 1
    assert summed.plus([_activity("Withdrawals", 0.0)], date(2026, 2, 1)).unpriced == 0
    assert summed.explain({"CAD": 400.5, "USD": 0.0}, 100.0)
    assert not summed.explain({"CAD": 900.0}, 1_000.0)
    assert not summed.explain({"CAD": 400.0, "USD": 50.0}, 1_000.0)


def test_total_growth_is_worth_less_everything_put_in():
    totals = portfolio.build_portfolio(_client(), [], now=NOW)["totals"]
    # 4,000 deposited in 2022 and 1,000 in December 2026, worth 12,050 now.
    assert totals["put_in_cad"] == 5_000 and totals["growth_cad"] == 7_050
    assert totals["growth_pct"] == pytest.approx(1.41)
    assert totals["growth_since"] == "2022-12-29"
    assert totals["growth_monthly_cad"] == pytest.approx(7_050 / 48, rel=0.01)
    assert totals["growth_checked"] is False  # these lines do not add up to the cash


def test_total_growth_of_no_accounts_is_zero_with_no_rate():
    totals = portfolio.total_growth([], date(2026, 12, 29))
    assert totals["growth_cad"] == 0 and totals["growth_since"] is None
    assert totals["growth_pct"] is None and totals["growth_monthly_cad"] is None


def test_read_account_keeps_the_older_lines_apart_from_the_recent_ones():
    account = portfolio.read_account(_client(), qt.QtAccount("12345282", "TFSA"), NOW)
    assert account.row["account"] == "TFSA ...282" and account.row["kind"] == "tfsa"
    assert account.kept.through == "2025-11-30" and account.kept.funding == {"CAD": 4_000.0}
    assert account.statements.through == "2026-12-29"
    assert account.statements.funding == {"CAD": 5_000.0}
    assert min(line.day for line in account.activities) == "2026-11-10"


def test_older_statements_reads_only_what_is_not_kept():
    asked: list[str] = []
    client, last = _client(asked), date(2026, 11, 30)
    kept = portfolio.Statements("2026-11-30", cash={"USD": 7.0})
    assert portfolio.older_statements(client, "12345282", kept, last) is kept and asked == []

    behind = portfolio.Statements("2026-10-31", cash={"USD": 7.0})
    summed = portfolio.older_statements(client, "12345282", behind, last)
    assert min(asked) == "2026-11-01"
    assert summed.through == "2026-11-30" and summed.cash == {"USD": 117.0}


def test_old_statements_are_read_once():
    asked: list[str] = []
    kept: dict[str, portfolio.Statements] = {}
    first = portfolio.build_portfolio(_client(asked), [], now=NOW, statements=kept)
    assert kept["TFSA ...282"].through == "2025-11-30"
    assert kept["TFSA ...282"].funding == {"CAD": 4_000.0}
    assert min(asked) < "2022"

    asked.clear()
    again = portfolio.build_portfolio(_client(asked), [], now=NOW, statements=kept)
    assert min(asked) == "2025-12-01" and again["totals"] == first["totals"]

    # A month on, only the month that left the income table is added to the sums.
    asked.clear()
    portfolio.build_portfolio(
        _client(asked), [], now=NOW.replace(year=2027, month=1), statements=kept
    )
    assert min(asked) == "2025-12-01" and kept["TFSA ...282"].through == "2025-12-31"


def test_a_failure_keeps_the_statements_already_summed(tmp_path):
    path = tmp_path / "p.json"
    ok = _client()

    def transport(url: str, headers: dict[str, str]) -> dict:
        if "/v1/accounts/" in url and "/999/" in url:
            raise qt.QuestradeError("HTTP 500")
        body = ok.transport(url, headers)
        if url.endswith("v1/accounts"):
            return {"accounts": [{**a, "status": "Active"} for a in body["accounts"]]}
        return body

    client = qt.QuestradeClient("https://api.test/", "a", transport=transport, sleep=lambda _: None)
    with pytest.raises(service.PlanError, match="HTTP 500"):
        portfolio.refresh_portfolio(path, lambda: client, NOW)
    kept = json.loads((tmp_path / portfolio.STATEMENTS_NAME).read_text(encoding="utf-8"))
    assert list(kept) == ["TFSA ...282"] and not path.exists()


def test_build_portfolio_states_everything_in_cad_and_masks_the_account():
    history = [{"day": "2026-12-01", "equity_cad": 10_000.0, "growth_cad": 6_000.0}]
    page = portfolio.build_portfolio(_client(), history, now=NOW)

    (account,) = page["accounts"]  # the closed one is not asked about
    assert account["account"] == "TFSA ...282" and "12345282" not in json.dumps(page)
    assert account["access"] == "free"
    assert account["equity_cad"] == 12_050 and account["day_change_cad"] == 50
    assert account["cash"] == {"CAD": 500.0, "USD": 1_000.0} and account["cash_cad"] == 1_900
    (msft,) = account["positions"]
    assert msft["value_cad"] == pytest.approx(7_000)
    assert msft["open_pnl_cad"] == pytest.approx(1_400) and msft["open_pnl_pct"] == 0.25
    assert msft["annual_dividend_cad"] == pytest.approx(58.8)
    assert page["income"]["last_12_cad"] == pytest.approx(110 * 1.4)
    assert page["income"]["months"][-1]["interest"] == 5.0
    assert page["income"]["projected_dividends_cad"] == pytest.approx(58.8)
    assert page["totals"]["open_pnl_cad"] == pytest.approx(1_400)
    assert account["income_monthly_cad"] == pytest.approx(page["income"]["monthly_cad"])
    assert page["history"] == [
        *history,
        {"day": "2026-12-29", "equity_cad": 12_050, "growth_cad": 7_050},
    ]


def test_refresh_keeps_one_figure_per_day_and_never_drops_the_history(tmp_path):
    path = tmp_path / "reports" / "questrade-portfolio.json"
    kept = path.with_name(portfolio.HISTORY_NAME)
    portfolio.refresh_portfolio(path, _client, NOW)
    portfolio.refresh_portfolio(path, _client, NOW)
    payload = portfolio.refresh_portfolio(path, _client, NOW.replace(day=30))

    assert json.loads(path.read_text(encoding="utf-8")) == payload
    assert [p["day"] for p in json.loads(kept.read_text())] == ["2026-12-29", "2026-12-30"]

    # A spoiled statements file costs a longer read, nothing else.
    statements = path.with_name(portfolio.STATEMENTS_NAME)
    good = statements.read_text(encoding="utf-8")
    statements.write_text("{cut short", encoding="utf-8")
    portfolio.refresh_portfolio(path, _client, NOW)
    assert statements.read_text(encoding="utf-8") == good

    kept.write_text("{cut short")
    with pytest.raises(service.PlanError, match="not readable"):
        portfolio.refresh_portfolio(path, _client, NOW)
    assert kept.read_text() == "{cut short"


def test_a_questrade_failure_is_the_owner_facing_error_and_writes_nothing(tmp_path):
    def refuse(url, headers):
        raise qt.QuestradeError("HTTP 500")

    client = qt.QuestradeClient("https://api.test/", "a", transport=refuse, sleep=lambda _: None)
    with pytest.raises(service.PlanError, match="HTTP 500"):
        portfolio.refresh_portfolio(tmp_path / "p.json", lambda: client, NOW)
    assert list(tmp_path.iterdir()) == []


def test_the_command_writes_the_page_data(tmp_path, monkeypatch):
    from ibkr_trader.advisory import commands

    monkeypatch.setattr(commands, "connect", lambda env: _client())
    target = tmp_path / "p.json"
    result = CliRunner().invoke(cli.app, ["questrade", "portfolio", "--json", str(target)])
    assert result.exit_code == 0, result.output
    assert "1 account(s) written" in result.output
    assert json.loads(target.read_text(encoding="utf-8"))["accounts"]

    def refuse(env):
        raise service.PlanError("no login")

    monkeypatch.setattr(commands, "connect", refuse)
    commands_result = CliRunner().invoke(cli.app, ["questrade", "portfolio", "--json", "x.json"])
    assert commands_result.exit_code == 1 and "no login" in commands_result.output
    assert commands.questrade_portfolio.__doc__

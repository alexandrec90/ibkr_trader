"""What the Questrade accounts hold, how they are growing and what they pay. Read-only.

Four measures of growth:

- **today**: equity now against the start of the day, both from Questrade;
- **since bought**: each position's open profit, from Questrade;
- **in total**: equity now less every dollar ever put in, from the statement lines back to
  the first one. It counts sold positions and paid dividends too. It is for all accounts
  together: shares moved between two of them can carry no amount, so one account's own
  deposits may be unknown while the sum of both is exact;
- **over time**: that total, once per day this runs. Questrade keeps no history of what an
  account was worth, so ``HISTORY_NAME`` does, with a gap for every day nobody looked.

Reading every line takes minutes, so what is older than the income months is kept summed in
``STATEMENTS_NAME`` and read once. The lines must add up to the cash in the account; when
they do not, ``totals.growth_checked`` is false and the page says so.

Income is what was actually paid: dividends, interest and securities-lending payments off
the account statements, over the last 12 complete months and the current one.
"""

import json
import os
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from ibkr_trader.accounts import AccountType
from ibkr_trader.advisory import questrade as qt
from ibkr_trader.advisory.sync import account_kind, usdcad_from

HISTORY_NAME = "questrade-history.json"
STATEMENTS_NAME = "questrade-statements.json"
INCOME_MONTHS = 12
INCOME_KINDS = ("dividends", "interest", "lending", "fees")
FUNDING_TYPES = ("Deposits", "Withdrawals", "Transfers")
#: How far the lines may be from the cash, as a share of the account: a trade not settled
#: yet, never a missing deposit.
CASH_TOLERANCE = 0.005
DAYS_PER_MONTH = 365.25 / 12

#: How the money comes out of each account type. ``free``: no tax on the withdrawal itself;
#: ``taxed``: the withdrawal is income; ``locked``: not available before retirement.
ACCESS: dict[AccountType, str] = {
    AccountType.TFSA: "free",
    AccountType.NONREG: "free",
    AccountType.RRSP: "taxed",
    AccountType.FHSA: "taxed",
    AccountType.LIRA: "locked",
}


def income_kind(activity: qt.QtActivity) -> str | None:
    """Which of ``INCOME_KINDS`` a statement line is, or None when it is not income.

    Securities-lending payments come under "Other" and "Fees and rebates", and only their
    description tells them from a journal entry or a real fee."""
    if activity.description.lower().startswith("securities lending"):
        return "lending"
    return {"Dividends": "dividends", "Interest": "interest", "Fees and rebates": "fees"}.get(
        activity.type
    )


def months_back(day: date, count: int) -> date:
    """The first day of the month ``count`` months before ``day``'s."""
    index = day.year * 12 + day.month - 1 - count
    return date(index // 12, index % 12 + 1, 1)


def income_summary(lines: Iterable[tuple[str, str, float]], today: date) -> dict[str, Any]:
    """Monthly income from ``(day, kind, CAD amount)`` lines; a month with none reads zero.

    The average leaves the current month out: it is not over."""
    names = [months_back(today, n).strftime("%Y-%m") for n in range(INCOME_MONTHS, -1, -1)]
    months = {name: dict.fromkeys(INCOME_KINDS, 0.0) for name in names}
    for day, kind, amount in lines:
        if day[:7] in months:
            months[day[:7]][kind] += amount
    rows: list[dict[str, Any]] = [
        {"month": name, **kinds, "total": sum(kinds.values())} for name, kinds in months.items()
    ]
    total = sum(row["total"] for row in rows[:-1])
    return {"months": rows, "last_12_cad": total, "monthly_cad": total / INCOME_MONTHS}


@dataclass(frozen=True)
class Statements:
    """One account's lines through ``through``, summed, so they are never read again."""

    through: str
    first: str | None = None
    #: Every line's amount, per currency: the cash they leave.
    cash: dict[str, float] = field(default_factory=dict)
    #: Deposits, withdrawals and transfers only, per currency.
    funding: dict[str, float] = field(default_factory=dict)
    #: Deposits less withdrawals that carry no amount: shares moved between accounts. Over
    #: all accounts it is zero unless shares came from, or went, somewhere else.
    unpriced: int = 0

    def plus(self, lines: Iterable[qt.QtActivity], through: date) -> "Statements":
        cash, funding = defaultdict(float, self.cash), defaultdict(float, self.funding)
        first, unpriced = self.first, self.unpriced
        for line in lines:
            first = min(first or line.day, line.day)
            cash[line.currency] += line.amount
            if line.type in FUNDING_TYPES:
                funding[line.currency] += line.amount
                if not line.amount:
                    unpriced += -1 if line.type == "Withdrawals" else 1
        return Statements(through.isoformat(), first, dict(cash), dict(funding), unpriced)

    def explain(self, cash: dict[str, float], equity: float) -> bool:
        """Whether the lines add up to ``cash``."""
        allowed = max(1.0, equity * CASH_TOLERANCE)
        return all(
            abs(self.cash.get(ccy, 0.0) - cash.get(ccy, 0.0)) <= allowed
            for ccy in {*self.cash, *cash}
        )


@dataclass(frozen=True)
class _Account:
    row: dict[str, Any]
    activities: list[qt.QtActivity]
    usdcad: float
    #: Up to the income months, to keep; and up to today.
    kept: Statements
    statements: Statements

    def to_cad(self, amount: float, currency: str) -> float:
        return amount * self.usdcad if currency == "USD" else amount


def _position_row(
    position: qt.QtPosition, symbol: qt.QtSymbol | None, usdcad: float, equity_cad: float
) -> dict[str, Any]:
    fallback = "CAD" if position.symbol.upper().endswith(".TO") else "USD"
    currency = (symbol.currency.upper() if symbol else "") or fallback
    rate = usdcad if currency == "USD" else 1.0
    value_cad = position.market_value * rate
    dividend_yield = (symbol.dividend_yield if symbol else 0.0) / 100
    return {
        "symbol": position.symbol,
        "currency": currency,
        "quantity": position.quantity,
        "price": position.price,
        "average_entry": position.average_entry,
        "market_value": position.market_value,
        "value_cad": value_cad,
        "weight": value_cad / equity_cad if equity_cad > 0 else None,
        "open_pnl_cad": position.open_pnl * rate,
        "open_pnl_pct": position.open_pnl / position.total_cost if position.total_cost else None,
        "day_pnl_cad": position.day_pnl * rate,
        "dividend_yield": dividend_yield,
        "annual_dividend_cad": value_cad * dividend_yield,
    }


def older_statements(
    client: qt.QuestradeClient, number: str, kept: Statements | None, last: date
) -> Statements:
    """Everything through ``last``: what is ``kept`` already, plus the lines since."""
    if kept is None:
        return Statements(last.isoformat()).plus(qt.activities_before(client, number, last), last)
    since = date.fromisoformat(kept.through) + timedelta(days=1)
    if since > last:
        return kept
    return kept.plus(qt.activities(client, number, first=since, last=last), last)


def read_account(
    client: qt.QuestradeClient,
    account: qt.QtAccount,
    now: datetime,
    kept: Statements | None = None,
) -> _Account:
    """One account's page row and its statement lines."""
    money = qt.balances(client, account.number)
    held = qt.positions(client, account.number)
    symbols = qt.symbols_by_id(client, sorted({p.symbol_id for p in held}))
    today = now.astimezone(qt.NEW_YORK).date()
    start = months_back(today, INCOME_MONTHS)
    older = older_statements(client, account.number, kept, start - timedelta(days=1))
    since = date.fromisoformat(older.through) + timedelta(days=1)
    lines = qt.activities(client, account.number, first=since, last=today)
    usdcad = usdcad_from(money.combined) or 1.0
    cad, opened = money.combined.get("CAD"), money.day_open.get("CAD")
    equity = cad.total_equity if cad else 0.0
    kind = account_kind(account.type)
    rows = [_position_row(p, symbols.get(p.symbol_id), usdcad, equity) for p in held]
    rows.sort(key=lambda r: -r["value_cad"])
    row = {
        "account": f"{account.type} ...{account.number[-3:]}",
        "kind": kind.value,
        "access": ACCESS[kind],
        "equity_cad": equity,
        "day_change_cad": equity - opened.total_equity if opened else None,
        "open_pnl_cad": sum(r["open_pnl_cad"] for r in rows),
        "cash": {ccy: b.cash for ccy, b in money.per_currency.items()},
        "cash_cad": cad.cash if cad else 0.0,
        "position_count": len(held),
        "positions": rows,
        "open_orders": len(qt.open_orders(client, account.number, now=now)),
    }
    result = _Account(row, lines, usdcad, older, older.plus(lines, today))
    row["income_monthly_cad"] = income_summary(_income_lines([result]), today)["monthly_cad"]
    return result


def _income_lines(accounts: list[_Account]) -> list[tuple[str, str, float]]:
    return [
        (line.day, kind, account.to_cad(line.amount, line.currency))
        for account in accounts
        for line in account.activities
        if (kind := income_kind(line))
    ]


def total_growth(accounts: list[_Account], today: date) -> dict[str, Any]:
    """What the accounts are worth beyond the money put in, since the first statement line."""
    equity = sum(a.row["equity_cad"] for a in accounts)
    put_in = sum(
        a.to_cad(amount, ccy) for a in accounts for ccy, amount in a.statements.funding.items()
    )
    first = min((a.statements.first for a in accounts if a.statements.first), default=None)
    growth = equity - put_in
    months = (today - date.fromisoformat(first)).days / DAYS_PER_MONTH if first else 0.0
    return {
        "put_in_cad": put_in,
        "growth_cad": growth,
        "growth_pct": growth / put_in if put_in > 0 else None,
        "growth_monthly_cad": growth / months if months >= 1 else None,
        "growth_since": first,
        "growth_checked": sum(a.statements.unpriced for a in accounts) == 0
        and all(a.statements.explain(a.row["cash"], a.row["equity_cad"]) for a in accounts),
    }


def _totals(accounts: list[_Account], today: date) -> dict[str, Any]:
    rows = [a.row for a in accounts]
    return {
        "equity_cad": sum(r["equity_cad"] for r in rows),
        "cash_cad": sum(r["cash_cad"] for r in rows),
        "day_change_cad": sum(r["day_change_cad"] or 0.0 for r in rows),
        "open_pnl_cad": sum(r["open_pnl_cad"] for r in rows),
        **total_growth(accounts, today),
    }


def build_portfolio(
    client: qt.QuestradeClient,
    history: list[dict[str, Any]],
    *,
    now: datetime,
    statements: dict[str, Statements] | None = None,
) -> dict[str, Any]:
    """The page's data; ``history`` is what earlier runs kept, today's figure added last.

    ``statements`` holds each account's older lines by masked name. It is filled in here."""
    statements = {} if statements is None else statements
    accounts = []
    for a in qt.accounts(client):
        if a.status == "Active":
            name = f"{a.type} ...{a.number[-3:]}"
            accounts.append(read_account(client, a, now, statements.get(name)))
            statements[name] = accounts[-1].kept
    rows = [a.row for a in accounts]
    this_day = now.astimezone(qt.NEW_YORK).date()
    today = this_day.isoformat()
    totals = _totals(accounts, this_day)
    point = {"day": today, **{key: totals[key] for key in ("equity_cad", "growth_cad")}}
    income = income_summary(_income_lines(accounts), this_day)
    income["projected_dividends_cad"] = sum(
        p["annual_dividend_cad"] for r in rows for p in r["positions"]
    )
    return {
        "generated_at": now.isoformat(),
        "usdcad": next((a.usdcad for a in accounts if a.usdcad != 1.0), None),
        "totals": totals,
        "accounts": rows,
        "income": income,
        "history": [*(p for p in history if p["day"] != today), point],
    }


def _replace_json(path: Path, value: Any) -> None:
    """Whole or not at all: the page may be reading the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(part, path)


def _read_statements(path: Path) -> dict[str, Statements]:
    """What earlier runs summed. An unreadable file is read again from Questrade instead."""
    try:
        return {k: Statements(**v) for k, v in json.loads(path.read_text("utf-8")).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def refresh_portfolio(
    path: Path,
    connect: Callable[[], qt.QuestradeClient] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read every account, then write ``path`` and the history beside it.

    Raises ``advisory.service.PlanError`` with the owner-facing reason."""
    from ibkr_trader.advisory import service

    history_path = path.with_name(HISTORY_NAME)
    try:
        history = json.loads(history_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        history = []
    except json.JSONDecodeError as exc:
        # Never overwritten: it is the only record of what the accounts were worth.
        raise service.PlanError(f"{history_path} is not readable: {exc}") from exc
    client = (connect or service.connect)()
    statements_path = path.with_name(STATEMENTS_NAME)
    statements = _read_statements(statements_path)
    before = dict(statements)
    try:
        payload = build_portfolio(
            client, history, now=now or datetime.now(tz=UTC), statements=statements
        )
    except qt.QuestradeError as exc:
        raise service.PlanError(str(exc)) from exc
    finally:
        if statements != before:  # the accounts read before a failure are not read again
            _replace_json(statements_path, {k: asdict(v) for k, v in statements.items()})
    _replace_json(history_path, payload["history"])
    _replace_json(path, payload)
    return payload

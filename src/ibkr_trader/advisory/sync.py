"""Build the planner's inputs from the live Questrade accounts and a strategy's targets."""

from collections import defaultdict
from dataclasses import replace
from datetime import datetime

from ibkr_trader.accounts import AccountType
from ibkr_trader.advisory import questrade as qt
from ibkr_trader.advisory.planner import AccountState, Holding, OpenOrder, Target
from ibkr_trader.advisory.targets import (
    StrategyTargets,
    TargetWeight,
    questrade_candidates,
    stored_symbol,
)
from ibkr_trader.signals.portfolio import BROAD_ETF_SYMBOLS

#: Questrade's account-type enumeration -> the tax profile the planner applies. Spousal
#: and locked-in RRSPs share their parent plan's US-withholding treatment; anything else
#: (Margin, Cash) is non-registered.
QT_ACCOUNT_KINDS: dict[str, AccountType] = {
    "TFSA": AccountType.TFSA,
    "RRSP": AccountType.RRSP,
    "SRRSP": AccountType.RRSP,
    "FHSA": AccountType.FHSA,
    "LIRA": AccountType.LIRA,
    "LRRSP": AccountType.LIRA,
}


def account_kind(qt_type: str) -> AccountType:
    return QT_ACCOUNT_KINDS.get(qt_type.upper(), AccountType.NONREG)


def usdcad_from(combined: dict[str, qt.QtBalance]) -> float | None:
    """CAD per USD implied by the account's combined equity, stated in both currencies."""
    cad, usd = combined.get("CAD"), combined.get("USD")
    if cad and usd and cad.total_equity > 0 and usd.total_equity > 0:
        return cad.total_equity / usd.total_equity
    return None


def _currency(symbol: str, meta: dict[int, qt.QtSymbol], symbol_id: int) -> str:
    """The listing currency from Questrade's symbol record; the ``.TO`` suffix only as a
    fallback when the record is missing."""
    if symbol_id in meta and meta[symbol_id].currency:
        return meta[symbol_id].currency.upper()
    return "CAD" if symbol.upper().endswith(".TO") else "USD"


def _open_buys(
    working: list[qt.QtOpenOrder], meta: dict[int, qt.QtSymbol]
) -> tuple[dict[str, float], dict[str, float]]:
    """What the open buy orders will spend: by symbol, and by currency."""
    by_symbol: dict[str, float] = defaultdict(float)
    by_currency: dict[str, float] = defaultdict(float)
    for order in working:
        if order.side.startswith("Buy"):
            # A market or stop order names no limit: the last close stands in for it.
            known = meta.get(order.symbol_id)
            price = order.limit_price or (known.prev_close if known else None) or 0.0
            value = order.open_quantity * price
            by_symbol[order.symbol] += value
            by_currency[_currency(order.symbol, meta, order.symbol_id)] += value
    return dict(by_symbol), dict(by_currency)


def account_state(
    client: qt.QuestradeClient, account: qt.QtAccount, *, now: datetime | None = None
) -> AccountState:
    money = qt.balances(client, account.number)
    held = qt.positions(client, account.number)
    working = qt.open_orders(client, account.number, now=now)
    meta = qt.symbols_by_id(
        client, sorted({p.symbol_id for p in held} | {o.symbol_id for o in working})
    )
    pending_buys, committed = _open_buys(working, meta)
    usdcad = usdcad_from(money.combined) or 1.0
    cad = money.combined.get("CAD")
    kind = account_kind(account.type)
    return AccountState(
        number=account.number,
        kind=kind,
        label=account.type,
        equity_cad=cad.total_equity if cad else 0.0,
        usdcad=usdcad,
        available={
            ccy: max(0.0, min(b.cash - committed.get(ccy, 0.0), b.buying_power))
            for ccy, b in money.per_currency.items()
        },
        holdings=tuple(
            Holding(
                p.symbol,
                _currency(p.symbol, meta, p.symbol_id),
                p.quantity,
                p.price,
                broad_etf=stored_symbol(p.symbol) in BROAD_ETF_SYMBOLS,
            )
            for p in held
        ),
        pending_buys=pending_buys,
        pending_sells=frozenset(o.symbol for o in working if o.side.startswith("Sell")),
        open_orders=tuple(
            OpenOrder(
                symbol=o.symbol,
                side=o.side,
                quantity=o.open_quantity,
                currency=_currency(o.symbol, meta, o.symbol_id),
                limit_price=o.limit_price,
                order_id=o.order_id,
                good_until=o.good_until,
            )
            for o in working
        ),
        # A margin account's buying power is a loan limit, so it says nothing about orders.
        reserved={}
        if kind is AccountType.NONREG
        else {
            ccy: max(0.0, b.cash - committed.get(ccy, 0.0) - b.buying_power)
            for ccy, b in money.per_currency.items()
        },
    )


def with_volatility(state: AccountState, volatility: dict[tuple[str, str], float]) -> AccountState:
    """``state`` with each holding's daily volatility, keyed ``(symbol, currency)``."""
    holdings = tuple(
        replace(h, daily_vol=volatility.get((h.symbol, h.currency))) for h in state.holdings
    )
    return replace(state, holdings=holdings)


def account_states(client: qt.QuestradeClient) -> list[AccountState]:
    return [account_state(client, a) for a in qt.accounts(client) if a.status == "Active"]


def _resolve(client: qt.QuestradeClient, weight: TargetWeight) -> qt.QtSymbol | None:
    for name in questrade_candidates(weight.symbol, weight.currency):
        found = qt.symbol_by_name(client, name)
        if found and found.tradable and found.currency.upper() == weight.currency.upper():
            return found
    return None


def resolve_targets(
    client: qt.QuestradeClient, targets: StrategyTargets
) -> tuple[list[Target], list[str]]:
    """Map the snapshot's names onto tradable Questrade listings and price them."""
    notes: list[str] = []
    resolved: list[tuple[TargetWeight, qt.QtSymbol]] = []
    for weight in targets.weights:
        symbol = _resolve(client, weight)
        if symbol is None:
            notes.append(f"{weight.symbol}: no tradable {weight.currency} listing on Questrade")
            continue
        resolved.append((weight, symbol))
    live = qt.quotes(client, [s.symbol_id for _, s in resolved])
    out: list[Target] = []
    for weight, symbol in resolved:
        quote = live.get(symbol.symbol_id)
        price = (quote.last if quote else None) or symbol.prev_close
        if price is None:
            notes.append(f"{symbol.symbol}: no quote or previous close; skipped")
            continue
        out.append(
            Target(
                symbol=symbol.symbol,
                currency=symbol.currency.upper(),
                weight=weight.weight,
                price=price,
                tick=symbol.tick_for(price),
                daily_vol=weight.daily_vol,
                broad_etf=weight.broad_etf,
                delayed=quote is None or quote.delayed,
            )
        )
    return out, notes

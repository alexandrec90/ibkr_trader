"""Keep or cancel, for the orders already working at Questrade."""

import pytest

from ibkr_trader.accounts import AccountType
from ibkr_trader.advisory.planner import AccountState, Holding, OpenOrder, PlanConfig, Target
from ibkr_trader.advisory.review import review_orders

CONFIG = PlanConfig()
SPY = Target("SPY", "USD", 0.3, 100.0, daily_vol=0.01, broad_etf=True)
MKTX = Target("MKTX", "USD", 0.06, 100.0, daily_vol=0.01)


def _review(order: OpenOrder, *holdings: Holding, equity: float = 14_000.0):
    pending = {order.symbol: order.quantity * (order.limit_price or 0)} if order.is_buy else {}
    state = AccountState(
        number="123",
        kind=AccountType.TFSA,
        label="TFSA",
        equity_cad=equity,
        usdcad=1.4,
        available={"USD": 1_000.0},
        holdings=holdings,
        pending_buys=pending,
        open_orders=(order,),
    )
    (review,) = review_orders(state, [SPY, MKTX], CONFIG)
    assert review.order is order
    return review


def _order(symbol: str, side: str, quantity: float, limit: float | None) -> OpenOrder:
    return OpenOrder(symbol, side, quantity, "USD", limit)


def test_an_order_the_plan_agrees_with_is_kept():
    review = _review(_order("SPY", "Buy", 10, 99.0))
    assert not review.cancel and review.reason == "fits the plan"


@pytest.mark.parametrize(
    ("order", "why"),
    [
        (_order("NVDA", "Buy", 10, 99.0), "the strategy does not hold NVDA; frees USD 990"),
        (_order("MKTX", "Buy", 40, 99.0), "past the cap"),  # 40% of the account
        (_order("SPY", "Sell", 10, 101.0), "the strategy wants more SPY"),
        (_order("SPY", "Buy", 10, 80.0), "-20% from the market"),
    ],
)
def test_an_order_against_the_plan_or_out_of_reach_is_cancelled(order, why):
    review = _review(order, Holding("SPY", "USD", 10, 100.0))
    assert review.cancel and why in review.reason


def test_a_sell_outside_the_strategy_is_kept_until_it_is_out_of_reach():
    held = Holding("META", "USD", 10, 100.0, daily_vol=0.01)
    assert not _review(_order("META", "Sell", 5, 107.0), held).cancel
    assert _review(_order("META", "Sell", 5, 150.0), held).cancel


def test_an_order_with_no_limit_or_in_an_empty_account_is_never_called_out_of_reach():
    assert not _review(_order("SPY", "Buy", 1, None)).cancel
    empty = _review(_order("SPY", "Buy", 1, 1.0), equity=0.0)
    assert not empty.cancel and empty.reason == "nothing to judge it by"

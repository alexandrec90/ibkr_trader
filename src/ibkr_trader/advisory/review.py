"""Judge the orders already working at Questrade against the plan. Pure: no I/O.

An open order is kept unless one of these holds, and the reason is always given:

- a buy of a name the strategy does not hold, whose cash the plan could use;
- a buy that would take a stock past the position cap;
- a sell of a name the strategy wants more of;
- a limit so far from the market (``dead_order_sigmas`` monthly deviations) that it only
  ties up cash or shares.
"""

from ibkr_trader.advisory.planner import (
    AccountState,
    OpenOrder,
    OrderReview,
    PlanConfig,
    Target,
    monthly_volatility,
)


def _against_the_strategy(
    order: OpenOrder, state: AccountState, target: Target | None, config: PlanConfig
) -> str | None:
    """Why the strategy would not have placed ``order``, or None."""
    held = state.held_value(order.symbol)  # open buys included
    weight = state.to_cad(held, order.currency) / state.equity_cad
    if order.is_buy:
        if target is None:
            value = order.quantity * (order.limit_price or 0.0)
            return f"the strategy does not hold {order.symbol}; frees {order.currency} {value:,.0f}"
        if not target.broad_etf and weight > config.max_position_pct + config.trim_band:
            return f"would take {order.symbol} to {weight:.0%}, past the cap"
        return None
    if target is not None and weight < target.weight:
        return f"the strategy wants more {order.symbol} ({weight:.0%} held, {target.weight:.0%})"
    return None


def _out_of_reach(
    order: OpenOrder, state: AccountState, target: Target | None, config: PlanConfig
) -> str | None:
    """Why ``order`` will not fill in any month like the recent ones, or None."""
    held = next((h for h in state.holdings if h.symbol == order.symbol), None)
    known = target or held
    if known is None or known.price <= 0 or not order.limit_price:
        return None
    away = order.limit_price / known.price - 1
    patience = config.dead_order_sigmas * monthly_volatility(known.daily_vol, config)
    waiting = away < 0 if order.is_buy else away > 0
    if waiting and abs(away) > patience:
        return f"its limit is {away:+.0%} from the market; unlikely to fill"
    return None


def review_orders(
    state: AccountState, targets: list[Target], config: PlanConfig
) -> list[OrderReview]:
    """Keep or cancel, for every open order of one account."""
    if state.equity_cad <= 0:
        return [OrderReview(order, False, "nothing to judge it by") for order in state.open_orders]
    by_symbol = {t.symbol: t for t in targets}
    reviews = []
    for order in state.open_orders:
        target = by_symbol.get(order.symbol)
        why = _against_the_strategy(order, state, target, config) or _out_of_reach(
            order, state, target, config
        )
        reviews.append(OrderReview(order, why is not None, why or "fits the plan"))
    return reviews

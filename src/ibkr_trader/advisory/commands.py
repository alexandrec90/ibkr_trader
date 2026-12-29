"""``ibkr-trader questrade ...``: read-only Questrade sync and order recommendations.

Registered on the root app by ``ibkr_trader.cli``. Heavy imports stay inside each
command, as everywhere else in the CLI.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import typer

from ibkr_trader.advisory.service import ENV_FILE, PlanError, connect

if TYPE_CHECKING:
    from ibkr_trader.advisory.questrade import QuestradeClient

questrade_app = typer.Typer(
    help="Read-only Questrade sync and limit-order recommendations. Never places an order."
)

DEFAULT_CSV = "reports/questrade-plan.csv"
DEFAULT_PORTFOLIO = "reports/questrade-portfolio.json"


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=1)


def _connect() -> "QuestradeClient":
    try:
        return connect(ENV_FILE)
    except PlanError as exc:
        _fail(str(exc))


@questrade_app.command("check")
def questrade_check() -> None:
    """List each account's equity and spendable cash: proves the login works from this PC."""
    from ibkr_trader.advisory.questrade import QuestradeError
    from ibkr_trader.advisory.report import account_line
    from ibkr_trader.advisory.sync import account_states

    client = _connect()
    try:
        states = account_states(client)
    except QuestradeError as exc:
        _fail(str(exc))
    for state in states:
        typer.echo(account_line(state))
    typer.echo(f"{len(states)} active account(s)")


@questrade_app.command("portfolio")
def questrade_portfolio(
    json_path: str = typer.Option(DEFAULT_PORTFOLIO, "--json", help="where the data is written"),
) -> None:
    """Record every account's positions, cash, growth and income: the Questrade page's data."""
    from ibkr_trader.advisory.portfolio import refresh_portfolio

    try:
        payload = refresh_portfolio(Path(json_path), lambda: connect(ENV_FILE))
    except PlanError as exc:
        _fail(str(exc))
    totals, income = payload["totals"], payload["income"]
    typer.echo(
        f"equity CAD {totals['equity_cad']:,.0f}, today {totals['day_change_cad']:+,.0f}, "
        f"open profit {totals['open_pnl_cad']:+,.0f}, "
        f"total growth {totals['growth_cad']:+,.0f}; "
        f"income {income['monthly_cad']:,.0f} a month over the last 12"
    )
    typer.echo(f"{len(payload['accounts'])} account(s) written to {json_path}")


@questrade_app.command("session", hidden=True)
def questrade_session() -> None:
    """Answer another PC over SSH: one JSON line holding a session, or why there is none.

    Its stdin is two lines, either blank: that PC's own token, and an access token
    Questrade refused. The answer is a credential."""
    import sys

    from ibkr_trader.advisory.session import answer

    offered, refused = sys.stdin.readline().strip(), sys.stdin.readline().strip()
    typer.echo(answer(offered, refused))


@questrade_app.command("plan")
def questrade_plan(
    strategy: str = typer.Option(
        ..., help="the strategy whose latest forward snapshot sets the target book"
    ),
    min_order: float = typer.Option(
        1000.0, min=0, help="smallest order worth placing, in CAD; small accounts hold fewer names"
    ),
    max_position: float = typer.Option(
        0.20, min=0.01, max=1.0, help="cap on any single stock's share of an account (ETFs exempt)"
    ),
    max_new: int = typer.Option(3, min=0, help="most names opened per account per run"),
    exits: bool = typer.Option(
        False, "--exits", help="also sell holdings that are outside the strategy"
    ),
    fx_hassle: float = typer.Option(
        0.015,
        min=0,
        max=0.5,
        help="your own price on converting currency, per conversion, on top of Questrade's 1.5%",
    ),
    csv_path: str = typer.Option(DEFAULT_CSV, "--csv", help="where the order tickets are written"),
) -> None:
    """Recommend laddered limit orders for every Questrade account. Advisory only.

    The full plan is also written as JSON beside the CSV, which is what `ibkr-trader ui`
    shows without spending the token again.
    """
    from ibkr_trader.advisory.planner import PlanConfig
    from ibkr_trader.advisory.report import format_plans, write_csv, write_json
    from ibkr_trader.advisory.service import make_plan

    config = PlanConfig(
        min_order_cad=min_order,
        max_position_pct=max_position,
        max_new_names=max_new,
        exits=exits,
        fx_hassle_pct=fx_hassle,
    )
    try:
        result = make_plan(strategy, config, datetime.now(tz=UTC).date())
    except PlanError as exc:
        _fail(str(exc))
    for line in format_plans(result.plans, result.title, result.notes):
        typer.echo(line)
    count = write_csv(result.plans, Path(csv_path))
    json_path = Path(csv_path).with_suffix(".json")
    write_json(result, json_path, config)
    typer.echo(f"\n{count} order ticket(s) written to {csv_path} (full plan: {json_path})")

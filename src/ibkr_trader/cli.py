"""Typer CLI — entry point `ibkr-trader` (see [project.scripts] in pyproject.toml)."""

import csv
import math
import sys
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast

import typer

from ibkr_trader.advisory.commands import questrade_app

if TYPE_CHECKING:  # the CLI imports its heavy modules lazily, per command
    from ibkr_trader.accounts import AccountType
    from ibkr_trader.backtest.engine import RegisteredStrategyConfig
    from ibkr_trader.backtest.universe import UniverseSpec
    from ibkr_trader.config import Settings

# Output uses "→"/"·", which legacy Windows consoles (cp1252) can't encode — degrade those
# characters to "?" there instead of crashing. UTF-8 terminals are unaffected.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")

app = typer.Typer(help="ibkr-trader: ingestion, backtesting and (paper) trading via IBKR.")
ingest_app = typer.Typer(help="Run one ingestion connector.")
app.add_typer(ingest_app, name="ingest")
backtest_app = typer.Typer(help="Backtest strategies over stored data and compare runs.")
app.add_typer(backtest_app, name="backtest")
train_app = typer.Typer(help="Train the ML long-term model on stored data (needs the [ml] extra).")
app.add_typer(train_app, name="train")
snapshot_app = typer.Typer(help="Record and score broker-free forward strategy snapshots.")
app.add_typer(snapshot_app, name="snapshot")
paper_app = typer.Typer(help="Trade the configured strategy on the IBKR paper account.")
app.add_typer(paper_app, name="paper")
archive_app = typer.Typer(
    help="Offload cold data (intraday bars, scored raw payloads) to object storage as Parquet, "
    "and restore it (docs/operations/remote-archive.md; needs the [archive] extra + "
    "ARCHIVE_* in .env)."
)
app.add_typer(archive_app, name="archive")
sentiment_app = typer.Typer(help="Manage local sentiment models and re-score stored text.")
app.add_typer(sentiment_app, name="sentiment")
app.add_typer(questrade_app, name="questrade")


@app.callback()
def _configure() -> None:
    """Runs before every subcommand: hand the shared data-lake package our config + engine.

    The connectors and the archive live in the ``data_lake`` package now and own neither, so
    without this any ``ingest``/``archive`` command would raise rather than reach for a
    database (docs/plans/active/data-lake.md, Phase 2).
    """
    from ibkr_trader.lake import configure_lake

    configure_lake()


class TrainSearch(StrEnum):
    """Supported LightGBM capacity selectors exposed by ``train run``."""

    optuna = "optuna"
    grid = "grid"


def _read_universe(universe_file: str, symbols: str) -> list[str]:
    """Universe symbols from --symbols (comma-separated) or one-per-line --universe-file."""
    if symbols.strip():
        universe = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    else:
        try:
            with open(universe_file) as handle:
                universe = [line.strip().upper() for line in handle if line.strip()]
        except OSError as exc:
            raise typer.BadParameter(f"cannot read {universe_file!r}: {exc}") from None
    if not universe:
        raise typer.BadParameter("empty universe")
    return universe


#: Help for the model commands' ``--universe``, shared so ``train run`` and ``backtest oos``
#: cannot drift apart on what they train and judge a model on.
_MODEL_UNIVERSE_HELP = (
    "'sp500+ipos' = the S&P 500 as it stood on each date (incl. later-delisted members), "
    "every priced IPO listing from its first bar (incl. failures) and the broad ETFs; "
    "'sp500' = the same without the IPOs; or a one-symbol-per-line file of today's names "
    "(survivor-biased)"
)

#: The named ``--universe`` values of the model commands → whether each adds the IPO cohort.
_MODEL_UNIVERSES = {"sp500": False, "sp500+ipos": True}


_HOLDING_FLOOR_HELP = (
    "minimum as-of listing history in trading days before a name may be HELD "
    "(the fold models still train on young listings)"
)


def _model_universe(universe: str, symbols: str) -> "UniverseSpec":
    """The universe behind a model command's ``--universe``/``--symbols``.

    ``sp500`` → the point-in-time index with the broad ETFs loaded ungated beside it, and
    ``sp500+ipos`` → that plus the IPO cohort; a file or ``--symbols`` → that curated list as
    the whole universe.
    """
    from ibkr_trader.backtest.universe import SP500, UniverseSpec
    from ibkr_trader.signals.portfolio import BROAD_ETF_SYMBOLS

    named = universe.strip().lower()
    if not symbols.strip() and named in _MODEL_UNIVERSES:
        etfs = tuple(sorted(BROAD_ETF_SYMBOLS))
        return UniverseSpec(etfs, SP500, ipo_cohort=_MODEL_UNIVERSES[named])
    return UniverseSpec(tuple(_read_universe(universe, symbols)))


@app.command("check-data")
def check_data(
    symbols: str = typer.Option("", help="comma-separated symbols to validate"),
    universe_file: str = typer.Option("", help="symbols to validate, one per line"),
    days: int = typer.Option(365, min=1, help="recent calendar days to inspect"),
):
    """Validate recent downstream price inputs without repairing or deleting bad rows."""
    from datetime import UTC, datetime, timedelta

    from pandera.errors import SchemaErrors

    from ibkr_trader.backtest.engine import _load_series
    from ibkr_trader.db.session import get_session
    from ibkr_trader.signals.schemas import format_schema_errors

    if bool(symbols.strip()) == bool(universe_file.strip()):
        raise typer.BadParameter("provide exactly one of --symbols or --universe-file")
    universe = _read_universe(universe_file, symbols)
    now = datetime.now(UTC)
    start = now - timedelta(days=days)
    # Include provider-glitch rows dated after now so ts_not_future can report them.
    far_future = datetime.max.replace(tzinfo=UTC)
    checked_rows = 0
    failures = 0

    with get_session() as session:
        for symbol in universe:
            try:
                series = _load_series(session, symbol, start, far_future, validate=True)
            except SchemaErrors as exc:
                failures += 1
                typer.echo(f"{symbol}: data-quality violations", err=True)
                for line in format_schema_errors(exc):
                    typer.echo(f"  {line}", err=True)
                continue
            if series is None:
                typer.echo(f"{symbol}: no recent daily bars")
                continue
            checked_rows += len(series.dates)
            typer.echo(f"{symbol}: ok ({len(series.dates)} rows)")

    if failures:
        typer.echo(f"FAILED: {failures} instrument(s) violated the price schema", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"OK: {checked_rows} recent price rows passed")


@app.command("events")
def events_command(
    days: int = typer.Option(14, min=0, help="days ahead of today to include"),
    back: int = typer.Option(0, min=0, help="days before today to include (history)"),
    symbols: str = typer.Option(
        "", help="comma-separated tickers: narrows earnings/dividends/splits (macro stays)"
    ),
    kind: list[str] = typer.Option(
        [],
        help="keep only this kind (repeatable): fomc_meeting, boc_rate_announcement, "
        "data_release, earnings, ex_dividend, dividend_payment, split, ipo",
    ),
):
    """List stored market events: earnings, dividends, splits, FOMC / Bank of Canada / data
    releases, IPOs. Reads the database only; the `serve` jobs keep it filled."""
    from datetime import UTC, datetime, timedelta

    from ibkr_trader.db.session import get_session
    from ibkr_trader.events import format_events, load_events

    today = datetime.now(UTC).date()
    wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()] or None
    try:
        with get_session() as session:
            rows = load_events(
                session,
                today - timedelta(days=back),
                today + timedelta(days=days),
                symbols=wanted,
                kinds=kind or None,
            )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if not rows:
        typer.echo("no events stored for that window")
        return
    for line in format_events(rows):
        typer.echo(line)


@ingest_app.command("macro")
def ingest_macro():
    """Upsert rates and the macro calendar: FRED series and release dates (needs FRED_API_KEY),
    FOMC meetings, Bank of Canada rate and announcement schedule. The first run backfills.

    Each source runs even if another fails; the exit code is non-zero if any did.
    """
    from ibkr_trader.config import get_settings
    from ibkr_trader.scheduler import run_macro

    try:
        summary = run_macro(get_settings())
    except Exception as exc:  # the first failing source; the log names every one
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(", ".join(f"{key} {value}" for key, value in summary.items()))


@ingest_app.command("earnings-calendar")
def ingest_earnings_calendar():
    """Upsert Finnhub's earnings calendar (a week back to EARNINGS_CALENDAR_DAYS_AHEAD out)
    for instruments already tracked. Needs FINNHUB_KEY."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.scheduler import poll_earnings_calendar

    try:
        count = poll_earnings_calendar(get_settings())
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} earnings events")


@ingest_app.command("buybacks")
def ingest_buybacks(
    symbols: str = typer.Option(
        "", help="comma-separated tickers (default: every tracked symbol, as `serve` does)"
    ),
):
    """Upsert SEC XBRL buyback facts: repurchase cash, shares repurchased, programme size.
    Needs SEC_USER_AGENT. Non-SEC filers (TSX names) are skipped."""
    from ibkr_trader.scheduler import poll_buybacks

    try:
        if symbols.strip():
            from data_lake.ingestion.market.sec_xbrl import SecFactsConnector

            count = SecFactsConnector().fetch(symbols=_read_universe("", symbols))
        else:
            count = poll_buybacks()
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} SEC facts")


#: Account-summary tags `ibkr-check` prints; the full summary is ~30 tags per currency.
_CHECK_SUMMARY_TAGS = ("NetLiquidation", "TotalCashValue", "BuyingPower", "AvailableFunds")


def _mask_account(account_id: str) -> str:
    """``DU1234567`` -> ``DU…567``: enough to tell accounts apart, not enough to quote."""
    if len(account_id) <= 5:
        return "…"
    return f"{account_id[:2]}…{account_id[-3:]}"


def _format_price(value: float) -> str:
    return "n/a" if math.isnan(value) or value <= 0 else f"{value:.2f}"


def _connect_or_exit(*, readonly: bool):
    """A connected ``IbkrBroker``, or exit 1 with the gateway watch's advice."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.execution.ibkr_broker import IbkrBroker
    from ibkr_trader.gateway_watch import GatewayDown

    settings = get_settings()
    typer.echo(
        f"Connecting to {settings.ibkr_host}:{settings.ibkr_port} "
        f"(clientId={settings.ibkr_client_id}, env={settings.environment})"
    )
    broker = IbkrBroker()
    try:
        broker.connect(readonly=readonly)
    except GatewayDown as exc:
        typer.echo(f"error: {exc.summary}: {exc}. {exc.advice}".rstrip(), err=True)
        raise typer.Exit(code=1) from None
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    return broker


def _echo_plan(plan) -> None:
    from ibkr_trader.paper import format_trade

    typer.echo(
        f"{plan.strategy} (model {plan.model_version}) as of {plan.asof}: bars to "
        f"{plan.latest_bar_date} ({plan.stale_days} d old); sleeve {plan.value_cad:,.0f} CAD, "
        f"cash {plan.cash_cad:,.0f} CAD; {len(plan.weights)} target name(s), "
        f"{sum(plan.weights.values()):.0%} invested"
    )
    for trade in plan.trades:
        typer.echo(f"  {format_trade(trade)}")
    if not plan.trades:
        typer.echo("  no trades: every holding is within the rebalance band")
    for listing in plan.unmapped_positions:
        typer.echo(
            f"warning: position {listing} matches no stored instrument; left alone", err=True
        )
    for symbol, reason in plan.invalid_series.items():
        typer.echo(f"warning: left out {symbol}, its bars failed validation: {reason}", err=True)


@paper_app.command("plan")
def paper_plan():
    """Show the trades a rebalance would send now (read-only; sends nothing)."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session
    from ibkr_trader.paper import PaperTradingBlocked, run_rebalance

    broker = _connect_or_exit(readonly=True)
    try:
        result = run_rebalance(
            broker, get_settings(), session_factory=get_session, force=True, dry_run=True
        )
    except (PaperTradingBlocked, KeyError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        broker.disconnect()
    if result.plan is None:
        typer.echo(result.message)
        return
    _echo_plan(result.plan)


@paper_app.command("rebalance")
def paper_rebalance(
    force: bool = typer.Option(False, help="rebalance even if this month is already done"),
):
    """Sync fills, then send this month's rebalance orders to the paper account."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session
    from ibkr_trader.paper import PaperRebalanceIncomplete, PaperTradingBlocked, run_rebalance

    broker = _connect_or_exit(readonly=False)
    try:
        sync = broker.sync_orders()
        typer.echo(
            f"synced: {sync.orders_updated} order(s) updated, "
            f"{sync.executions_added} fill(s) recorded, {sync.working} working"
        )
        result = run_rebalance(broker, get_settings(), session_factory=get_session, force=force)
    except (PaperRebalanceIncomplete, PaperTradingBlocked, KeyError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        broker.disconnect()
    if result.plan is not None:
        _echo_plan(result.plan)
    typer.echo(f"{result.status}: {result.message}")


@paper_app.command("sync")
def paper_sync():
    """Record order statuses and fills from the gateway; list what is still working."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session
    from ibkr_trader.execution.ledger import working_orders

    broker = _connect_or_exit(readonly=False)
    try:
        sync = broker.sync_orders()
    finally:
        broker.disconnect()
    typer.echo(
        f"synced: {sync.orders_updated} order(s) updated, {sync.executions_added} fill(s) "
        f"recorded, {sync.working} working, {sync.unmatched} unknown to the gateway"
    )
    with get_session() as session:
        for row in working_orders(session, get_settings().environment):
            symbol = (row.raw or {}).get("symbol", f"instrument {row.instrument_id}")
            typer.echo(
                f"  #{row.id} {row.side.value} {row.quantity:g} {symbol} {row.status} "
                f"(filled {row.filled_quantity or 0:g})"
            )


@paper_app.command("cancel")
def paper_cancel(order_id: int = typer.Argument(..., help="local orders.id")):
    """Ask IBKR to cancel one working order (`paper sync` records the outcome)."""
    broker = _connect_or_exit(readonly=False)
    try:
        broker.cancel_order(order_id)
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        broker.disconnect()
    typer.echo(f"cancel requested for order {order_id}")


@paper_app.command("halt")
def paper_halt():
    """Emergency stop: create the halt file, which refuses every order until `paper resume`."""
    from ibkr_trader.config import get_settings

    path = Path(get_settings().trading_halt_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("halted by `ibkr-trader paper halt`\n", encoding="utf-8")
    typer.echo(f"trading halted: {path} exists; `ibkr-trader paper resume` lifts it")


@paper_app.command("resume")
def paper_resume():
    """Remove the halt file (TRADING_HALTED=true in .env still halts on its own)."""
    from ibkr_trader.config import get_settings

    settings = get_settings()
    path = Path(settings.trading_halt_file)
    path.unlink(missing_ok=True)
    still = " (but TRADING_HALTED is still true)" if settings.trading_halted else ""
    typer.echo(f"halt file removed{still}")


@app.command()
def ibkr_check(
    symbol: str = typer.Option("SPY", help="stock to fetch one delayed quote for"),
    currency: str = typer.Option("USD", help="currency of --symbol (CAD for a TSX listing)"),
):
    """Connect read-only to IB Gateway: server time, accounts, paper summary, a delayed quote.

    Exits 1 when the gateway is stopped, logged out, or logged into anything but the
    configured DU paper account. A missing quote is a warning only: the connection is the check.
    """
    broker = _connect_or_exit(readonly=True)
    try:
        typer.echo(f"server time:      {broker.server_time().isoformat()}")
        accounts = ", ".join(_mask_account(a) for a in broker.managed_accounts())
        typer.echo(f"managed accounts: {accounts}")
        typer.echo(f"paper account:    {_mask_account(broker.account_id)}")
        summary = broker.account_summary()
        for key, value in sorted(summary.items()):
            if key.split(":", 1)[0] in _CHECK_SUMMARY_TAGS:
                typer.echo(f"  {key:<24} {value}")
        typer.echo(f"positions:        {len(broker.positions())}")
        try:
            quote = broker.delayed_quote(symbol, currency)
        except RuntimeError as exc:
            typer.echo(f"warning: no quote: {exc}", err=True)
        else:
            if quote.has_price():
                typer.echo(
                    f"quote {quote.symbol} ({quote.currency}, market data type "
                    f"{quote.market_data_type}): bid {_format_price(quote.bid)} "
                    f"ask {_format_price(quote.ask)} last {_format_price(quote.last)} "
                    f"close {_format_price(quote.close)}"
                )
            else:
                typer.echo(f"warning: no delayed price for {symbol} arrived in time", err=True)
    finally:
        broker.disconnect()


@ingest_app.command("news")
def ingest_news(
    query: str = typer.Option("", help="search query, e.g. a company name"),
    symbol: str = typer.Option("", help="optional ticker to tag the stored articles with"),
    date_from: str = typer.Option("", help="YYYY-MM-DD (free tier only reaches ~1 month back)"),
    date_to: str = typer.Option("", help="YYYY-MM-DD"),
    mapping_file: str = typer.Option(
        "", help="batch mode: 'TICKER,search query' file (see news-keywords.txt)"
    ),
    refresh_after_hours: float = typer.Option(
        12.0,
        help="batch mode: skip symbols whose newsapi articles were fetched within this "
        "(free-tier articles are 24 h delayed → nothing new inside ~12 h; 0 = force)",
    ),
    max_requests: int = typer.Option(
        90, help="batch mode: request budget per run (free tier is 100/day)"
    ),
):
    """Upsert NewsAPI headlines. Ad-hoc: --query (+ --symbol tag). Batch: --mapping-file runs
    one request per stale symbol, skips freshly-fetched ones, and stops on the request budget
    or a key/quota failure — so re-runs are cheap and a dead key can't burn the day's quota.
    Free tier: ~100 req/day, articles delayed 24 h, first 100 results per search."""
    if mapping_file:
        from data_lake.ingestion.social.google_trends import read_mapping_file

        from ibkr_trader.scheduler import poll_newsapi_pairs

        try:
            pairs = read_mapping_file(mapping_file)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from None
        count = poll_newsapi_pairs(
            pairs, refresh_after_hours=refresh_after_hours, max_requests=max_requests
        )
        typer.echo(f"upserted {count} articles")
        return

    from data_lake.ingestion.news.newsapi import NewsApiConnector

    try:
        count = NewsApiConnector().fetch(
            query=query, symbol=symbol, date_from=date_from, date_to=date_to
        )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} articles")


@ingest_app.command("finnhub-news")
def ingest_finnhub_news(
    symbol: str = typer.Argument("", help="ticker (e.g. AAPL); omit and pass --universe-file"),
    date_from: str = typer.Option("", help="YYYY-MM-DD (default: last 7 days)"),
    date_to: str = typer.Option("", help="YYYY-MM-DD (default: today)"),
    universe_file: str = typer.Option(
        "", help="batch mode: pull news for every symbol in this file (one per line)"
    ),
    spacing_seconds: float = typer.Option(
        1.1, help="batch mode: delay between calls (free tier is 60/min)"
    ),
):
    """Upsert Finnhub company news. Pass a SYMBOL for one ticker, or --universe-file to batch a
    whole list (last-7-days window, spaced to respect the rate limit). Articles arrive tagged by
    symbol. Note: Finnhub's free company-news coverage is US-centric — TSX names may return
    nothing."""
    if universe_file:
        # Reuse the scheduler's batch helper: it spaces calls and skips a failing symbol.
        # Re-runs cost the same 1 call/symbol regardless of window; pass --date-from ~1 year
        # back for the initial backfill.
        from ibkr_trader.scheduler import poll_finnhub_news

        count = poll_finnhub_news(
            universe_file, spacing_seconds, date_from=date_from, date_to=date_to
        )
        typer.echo(f"upserted {count} articles")
        return

    if not symbol.strip():
        raise typer.BadParameter("provide a SYMBOL or --universe-file")

    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    try:
        count = FinnhubNewsConnector().fetch(symbol=symbol, date_from=date_from, date_to=date_to)
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} articles")


@ingest_app.command("finnhub-backfill")
def ingest_finnhub_backfill(
    universe_file: str = typer.Option(
        "tickers.txt", help="symbols to backfill, one per line (same file the serve poll uses)"
    ),
    days: int = typer.Option(365, help="rolling floor depth (Finnhub free tier serves ~1 year)"),
    chunk_days: int = typer.Option(30, help="window size; capped-looking windows split in half"),
    max_requests: int = typer.Option(
        2000, help="per-run API budget; the remainder resumes on the next run"
    ),
    spacing_seconds: float = typer.Option(1.1, help="delay between calls (free tier is 60/min)"),
):
    """Walk Finnhub company-news history backwards to the rolling floor for a whole universe.

    Resumable and idempotent: the cursor is each symbol's oldest stored article, so re-running
    (or the `serve` job, which runs this daily) only fetches what is still missing. The first
    full run takes a while — ~12 spaced calls per symbol, more where windows split.
    """
    from ibkr_trader.scheduler import backfill_finnhub_news

    try:
        count = backfill_finnhub_news(
            universe_file,
            backfill_days=days,
            chunk_days=chunk_days,
            max_requests=max_requests,
            request_spacing_seconds=spacing_seconds,
        )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} articles")


@ingest_app.command("ipo")
def ingest_ipo(
    since: str = typer.Option(
        "", help="EDGAR: first filing day, YYYY-MM-DD (default: resume from the newest row)"
    ),
    calendar_from: str = typer.Option(
        "",
        help="calendar: first deal day, YYYY-MM-DD, through today (default: the rolling "
        "week back / 90 days out); 2013-01-01 seeds the IPO cohort the models train on",
    ),
):
    """Upsert the Finnhub IPO calendar and EDGAR registration filings (S-1/F-1/DRS, 424B4, RW).

    The `serve` jobs run both every POLL_IPO_HOURS; pass --since a few weeks back once to seed
    the filings history, and --calendar-from once to seed the deal history `ingest ipo-prices`
    prices. EDGAR needs SEC_USER_AGENT; the calendar needs FINNHUB_KEY. Each source runs even
    if the other fails, and the exit code is non-zero if either did.
    """
    from datetime import date

    from data_lake.ingestion.market.finnhub_ipo import FinnhubIpoCalendarConnector
    from data_lake.ingestion.market.sec_edgar import EdgarRegistrationConnector

    window = {"date_from": calendar_from, "date_to": date.today().isoformat()}
    # Missing credentials and provider failures are RuntimeErrors (the connectors' provider
    # errors subclass it); anything else is a bug and should surface as a traceback.
    failed = False
    try:
        count = FinnhubIpoCalendarConnector().fetch(**(window if calendar_from else {}))
        typer.echo(f"ipo calendar: upserted {count} deals")
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"ipo calendar error: {exc}", err=True)
        failed = True
    try:
        count = EdgarRegistrationConnector().fetch(since=since or None)
        typer.echo(f"edgar filings: upserted {count} filings")
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"edgar filings error: {exc}", err=True)
        failed = True
    if failed:
        raise typer.Exit(code=1)


@ingest_app.command("index-membership")
def ingest_index_membership():
    """Download the S&P 500's point-in-time membership spans (fja05680/sp500, free).

    The `serve` job runs this daily; run it by hand once to seed the table before
    `ingest index-prices` has anything to price.
    """
    from ibkr_trader.scheduler import poll_index_membership

    try:
        count = poll_index_membership()
    except Exception as exc:  # network, parse, or the connector's refuse-to-wipe guard
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} S&P 500 membership spans")


@ingest_app.command("index-prices")
def ingest_index_prices(
    max_yahoo: int = typer.Option(
        0, min=0, help="Yahoo probes this run (0 = the INDEX_PRICES_MAX_YAHOO setting)"
    ),
):
    """Price S&P 500 membership spans that aren't priced yet: Yahoo first, then Tiingo for
    members that later delisted (needs TIINGO_API_KEY; paced under its free tier).

    Resumable: each run continues where the last stopped. The `serve` job runs it hourly.
    """
    from ibkr_trader.config import get_settings
    from ibkr_trader.scheduler import poll_index_prices

    settings = get_settings()
    if max_yahoo:
        settings = settings.model_copy(update={"index_prices_max_yahoo": max_yahoo})
    try:
        summary = poll_index_prices(settings)
    except Exception as exc:  # every attempted span failed: an outage, not a quiet run
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(", ".join(f"{key} {value}" for key, value in summary.items()))
    if not settings.tiingo_api_key:
        typer.echo("note: TIINGO_API_KEY is unset, so delisted members stay unpriced")


@ingest_app.command("ipo-prices")
def ingest_ipo_prices(
    max_yahoo: int = typer.Option(
        0, min=0, help="Yahoo probes this run (0 = the IPO_PRICES_MAX_YAHOO setting)"
    ),
):
    """Price the IPO cohort (Finnhub's priced deals since IPO_UNIVERSE_SINCE, failures
    included), then fill every instrument's listing date.

    Seed the deals once with `ingest ipo --calendar-from 2013-01-01`. Resumable: each run
    continues where the last stopped; dead listings need TIINGO_API_KEY and share its
    free-tier ledger with `ingest index-prices`. The `serve` job runs it hourly.
    """
    from ibkr_trader.config import get_settings
    from ibkr_trader.scheduler import poll_ipo_prices

    settings = get_settings()
    if max_yahoo:
        settings = settings.model_copy(update={"ipo_prices_max_yahoo": max_yahoo})
    try:
        summary = poll_ipo_prices(settings)
    except Exception as exc:  # every attempted listing failed: an outage, not a quiet run
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(", ".join(f"{key} {value}" for key, value in summary.items()))
    if not settings.tiingo_api_key:
        typer.echo("note: TIINGO_API_KEY is unset, so delisted IPOs stay unpriced")


@ingest_app.command("social")
def ingest_social(
    platform: list[str] = typer.Option(
        [], help="limit the load to a platform, e.g. reddit or x (repeatable; default: all)"
    ),
):
    """Load Reddit/X posts from social-scraper's archive export (needs ARCHIVE_BACKEND)."""
    from data_lake.ingestion.social.social_scraper import SocialScraperConnector

    try:
        count = SocialScraperConnector().fetch(platforms=platform or None)
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} posts")


@ingest_app.command("trends")
def ingest_trends(
    keywords: list[str] = typer.Option([], help="ad-hoc mode: up to 5 search terms"),
    mapping_file: str = typer.Option(
        "", help="batch mode: 'TICKER,search term' file (see trends-keywords.txt)"
    ),
    geo: str = typer.Option("", help='Trends region code; "" = worldwide, "CA" = Canada'),
    timeframe: str = typer.Option(
        "", help="pytrends timeframe (defaults: batch 'today 5-y', ad-hoc 'now 7-d')"
    ),
    refresh_after_days: float = typer.Option(
        14.0,
        help="batch mode: skip keywords whose stored series is younger than this "
        "(weekly buckets → nothing new inside 14 days; 0 = force full re-fetch)",
    ),
):
    """Upsert Google Trends interest. --mapping-file runs one request per keyword (~1 min each,
    own 0-100 scale per series) and defaults to a 5-year weekly window, so the first batch run
    doubles as backfill. Fresh keywords are skipped (see --refresh-after-days), so re-runs cost
    seconds and a partially-failed batch resumes from the failures."""
    if mapping_file:
        from data_lake.ingestion.social.google_trends import read_mapping_file

        from ibkr_trader.scheduler import poll_trends_pairs

        try:
            pairs = read_mapping_file(mapping_file)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from None
        typer.echo(f"polling {len(pairs)} keywords (~1 min per stale keyword, fresh skipped) ...")
        count = poll_trends_pairs(
            pairs,
            geo=geo,
            timeframe=timeframe or "today 5-y",
            refresh_after_days=refresh_after_days,
        )
        typer.echo(f"upserted {count} trend points")
        return

    from data_lake.ingestion.social.google_trends import DEFAULT_TIMEFRAME, GoogleTrendsConnector

    try:
        count = GoogleTrendsConnector().fetch(
            keywords=keywords, geo=geo, timeframe=timeframe or DEFAULT_TIMEFRAME
        )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} trend points")


@ingest_app.command("prices")
def ingest_prices(
    symbol: str = typer.Argument("", help="ticker; omit and pass --universe-file for batch"),
    source: str = typer.Option("fmp", help="fmp|yahoo|alpha_vantage|ibkr"),
    universe_file: str = typer.Option(
        "", help="batch mode (alpha_vantage only): one symbol per line (see tickers-av.txt)"
    ),
    refresh_after_days: float = typer.Option(
        1.0,
        help="batch mode: skip symbols whose newest stored bar is younger than this "
        "(1 = same-day reruns are free, 3 = also skip weekend runs, 0 = force)",
    ),
    max_requests: int = typer.Option(
        20, help="batch mode: fetch budget per run (Alpha Vantage free tier is ~25/day)"
    ),
    date_from: str = typer.Option(
        "",
        help="YYYY-MM-DD (fmp/yahoo): re-read from this day instead of the newest stored one, "
        "replacing stored bars -- heals a partial bar older than the newest day",
    ),
):
    """Upsert daily bars for one SYMBOL, or --universe-file to batch a list through Alpha
    Vantage under its tiny free budget (fresh symbols are skipped, quota errors abort)."""
    if date_from:
        from datetime import datetime

        if source not in ("fmp", "yahoo"):
            raise typer.BadParameter("--date-from is fmp/yahoo-only (the others ignore it)")
        try:
            datetime.strptime(date_from, "%Y-%m-%d")
        except ValueError:
            raise typer.BadParameter("--date-from must be YYYY-MM-DD") from None
    if universe_file:
        if source != "alpha_vantage":
            raise typer.BadParameter(
                "--universe-file batching is alpha_vantage-only "
                "(FMP/Yahoo have their own batch tasks)"
            )
        from data_lake.ingestion.market.alpha_vantage import fetch_universe, read_tickers_file

        try:
            symbols = read_tickers_file(universe_file)
        except OSError as exc:
            raise typer.BadParameter(f"cannot read {universe_file!r}: {exc}") from None
        count = fetch_universe(
            symbols, refresh_after_days=refresh_after_days, max_requests=max_requests
        )
        typer.echo(f"upserted {count} bars")
        return

    if not symbol.strip():
        raise typer.BadParameter("provide a SYMBOL or --universe-file")

    connectors = {
        "fmp": "data_lake.ingestion.market.fmp:FmpConnector",
        "yahoo": "data_lake.ingestion.market.yahoo:YahooConnector",
        "alpha_vantage": "data_lake.ingestion.market.alpha_vantage:AlphaVantageConnector",
        "ibkr": "data_lake.ingestion.market.ibkr_historical:IbkrHistoricalConnector",
    }
    if source not in connectors:
        raise typer.BadParameter(f"unknown source {source!r}")
    module_path, class_name = connectors[source].split(":")
    module = __import__(module_path, fromlist=[class_name])
    try:
        kwargs = {"date_from": date_from} if date_from else {}
        count = getattr(module, class_name)().fetch(symbol=symbol, **kwargs)
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} bars")


@ingest_app.command("fundamentals")
def ingest_fundamentals(symbol: str):
    """Upsert Yahoo corporate data (dividends, splits, the next ex-dividend date, share counts,
    statements, sector, earnings dates with EPS) for one symbol (e.g. AAPL, RY.TO). ETFs ingest
    dividends and splits only, gracefully. The `serve` job refreshes every tracked symbol
    weekly (FUNDAMENTALS_ROTATION_DAYS)."""
    from data_lake.ingestion.market.yahoo_fundamentals import YahooFundamentalsConnector

    try:
        count = YahooFundamentalsConnector().fetch(symbol=symbol)
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} rows")


@ingest_app.command("fx")
def ingest_fx(
    pair: str = typer.Option("USDCAD", help="currency pair, e.g. USDCAD (close = CAD per 1 USD)"),
    date_from: str = typer.Option("", help="YYYY-MM-DD"),
    date_to: str = typer.Option("", help="YYYY-MM-DD"),
    source: str = typer.Option(
        "fmp", help="fmp (official-ish, ~5y free history) | yahoo (deep history, ~2003+)"
    ),
):
    """Ingest daily FX rates (the simulator converts US holdings to CAD via these)."""
    from data_lake.ingestion.base import Connector

    connector: Connector
    if source == "fmp":
        from data_lake.ingestion.market.fmp_fx import FmpFxConnector

        connector = FmpFxConnector()
    elif source == "yahoo":
        from data_lake.ingestion.market.yahoo_fx import YahooFxConnector

        connector = YahooFxConnector()
    else:
        raise typer.BadParameter(f"unknown source {source!r} (fmp|yahoo)")

    try:
        count = connector.fetch(pair=pair, date_from=date_from, date_to=date_to)
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"upserted {count} FX bars for {pair.upper()}")


@backtest_app.command("run")
def backtest_run(
    strategy: str = typer.Option("momentum_lt", help="registered allocator name"),
    universe_file: str = typer.Option("tickers.txt", help="one symbol per line"),
    symbols: str = typer.Option("", help="comma-separated symbols (overrides --universe-file)"),
    account: str = typer.Option("", help="rrsp|tfsa|fhsa|lira|nonreg (default: config)"),
    start: str = typer.Option("2015-01-01", help="window start YYYY-MM-DD"),
    end: str = typer.Option("2025-01-01", help="window end YYYY-MM-DD"),
    eval_start: str = typer.Option(
        "",
        help="first decision date YYYY-MM-DD; bars from --start onward warm up features "
        "(e.g. --start 2008-06-01 --eval-start 2010-01-01 gives 2010 decisions a full "
        "momentum/history lookback instead of a year of forced cash)",
    ),
    start_capital: float = typer.Option(100_000.0, help="starting capital (CAD)"),
    min_history_days: int = typer.Option(
        252, min=1, help="minimum as-of listing history in trading days"
    ),
    no_persist: bool = typer.Option(False, "--no-persist", help="don't write a backtest_runs row"),
):
    """Simulate a long-term registered-account strategy over stored bars and report the P&L."""
    from datetime import UTC, datetime

    from ibkr_trader.accounts import AccountType
    from ibkr_trader.backtest.costs import RegisteredAccountCostModel
    from ibkr_trader.backtest.engine import BacktestEngine, RegisteredStrategyConfig
    from ibkr_trader.config import get_settings
    from ibkr_trader.signals.eligibility import EligibilityLimits
    from ibkr_trader.signals.portfolio import get_allocator

    try:
        # fail fast: unknown name lists the known allocators; ml_lt additionally needs the
        # [ml] extra (RuntimeError) and a trained artifact (FileNotFoundError)
        get_allocator(strategy)
    except (KeyError, RuntimeError, FileNotFoundError) as exc:
        raise typer.BadParameter(str(exc)) from None

    settings = get_settings()
    account_type = AccountType((account or settings.default_account).lower())

    universe = _read_universe(universe_file, symbols)

    start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    end_dt = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC)
    try:
        eval_start_date = datetime.strptime(eval_start, "%Y-%m-%d").date() if eval_start else None
    except ValueError:
        raise typer.BadParameter("--eval-start must be YYYY-MM-DD") from None
    if eval_start_date is not None and eval_start_date <= start_dt.date():
        raise typer.BadParameter("--eval-start must be after --start (it needs warm-up bars)")
    config = RegisteredStrategyConfig(
        account=account_type,
        start_capital=start_capital,
        annual_trade_budget=settings.annual_trade_budget,
        rebalance_band=settings.rebalance_band,
        benchmark_symbol=settings.benchmark_symbol,
        eligibility=EligibilityLimits(min_history_days=min_history_days),
        eval_start=eval_start_date,
    )
    cost_model = RegisteredAccountCostModel(
        churn_penalty_bps=settings.churn_penalty_bps,
        fx_conversion_bps=settings.fx_conversion_bps,
        assumed_us_dividend_yield=settings.us_dividend_yield_assumption,
    )

    try:
        result = BacktestEngine(cost_model=cost_model).run(
            strategy, universe, start_dt, end_dt, config=config, persist=not no_persist
        )
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    _print_backtest_result(result, account_type.value)


@backtest_app.command("lab")
def backtest_lab(
    universe: str = typer.Option(
        "sp500",
        help="'sp500' = the S&P 500 as it stood on each date (incl. later-delisted members) "
        "plus the broad ETFs; or a one-symbol-per-line file of today's names (survivor-biased)",
    ),
    account: str = typer.Option(
        "",
        help="rrsp|tfsa|fhsa|lira|nonreg (default: config); the report also re-runs the "
        "longest window in a contrasting account (RRSP, or TFSA for RRSP/LIRA) for the tax drag",
    ),
    full_start: str = typer.Option(
        "2010-01-04", help="first decision date of the longest window YYYY-MM-DD"
    ),
    mood: bool = typer.Option(
        True, "--mood/--no-mood", help="include the news/social-mood strategy"
    ),
    output: Path = typer.Option(Path("lab-report.html"), "--output", "-o"),
    open_browser: bool = typer.Option(True, "--open/--no-open"),
):
    """Compare the registered-account strategies over fresh-start windows weighted to recent
    data (since --full-start, last 5y/3y/1y) and write a static HTML report with charts.

    Read-only on the database (nothing persisted). Needs the report extra
    (uv sync --extra report).
    """
    import importlib.util
    import webbrowser
    from datetime import date

    if importlib.util.find_spec("plotly") is None:
        typer.echo("error: plotly is not installed — run `uv sync --extra report`", err=True)
        raise typer.Exit(code=1)
    lab_settings, full_start_date = _lab_settings(account, full_start)

    from ibkr_trader.backtest import lab
    from ibkr_trader.config import get_settings
    from ibkr_trader.dashboard.lab_report import build_lab_report
    from ibkr_trader.db.session import get_session
    from ibkr_trader.signals.mood import load_mood_panel

    point_in_time = universe.strip().lower() == "sp500"
    symbols = [] if point_in_time else _read_universe(universe, "")
    typer.echo(f"loading the {'S&P 500 point-in-time' if point_in_time else universe} universe...")
    with get_session() as session:
        if point_in_time:
            inputs = lab.load_index_inputs(session, full_start_date, date.today())
        else:
            inputs = lab.load_lab_inputs(session, symbols, full_start_date, date.today())
        model = get_settings().sentiment_model
        panel = load_mood_panel(session, model=model) if mood else None
    if not inputs.universe:
        typer.echo("error: no daily bars for that universe — ingest prices first", err=True)
        raise typer.Exit(code=1)
    calendar_end = max(day for series in inputs.universe.values() for day in series.dates)
    windows = lab.recent_windows(calendar_end, full_start_date)
    specs = lab.default_specs(panel)
    typer.echo(f"running {len(windows)} windows x {len(specs)} strategies...")
    result = lab.run_lab(inputs, specs, windows, lab_settings)
    result.mood_start = panel.first_day() if panel is not None else None
    output.write_text(build_lab_report(result), encoding="utf-8")
    typer.echo(_format_lab_verdict(result))
    typer.echo(f"wrote {output}")
    if open_browser:
        webbrowser.open(output.resolve().as_uri())


def _lab_settings(account: str, full_start: str):
    """Validate the lab's --account / --full-start into ``(LabSettings, full_start_date)``.

    Costs, trade budget and benchmark come from Settings like ``backtest run``; the compare
    account is the contrasting withholding regime — RRSP, or TFSA when the account is
    already treaty-exempt (RRSP/LIRA).
    """
    from dataclasses import replace
    from datetime import datetime

    from ibkr_trader.accounts import AccountType, get_profile
    from ibkr_trader.backtest import lab
    from ibkr_trader.backtest.costs import RegisteredAccountCostModel
    from ibkr_trader.backtest.engine import RegisteredStrategyConfig
    from ibkr_trader.config import get_settings

    settings = get_settings()
    try:
        account_type = AccountType((account or settings.default_account).lower())
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    try:
        start = datetime.strptime(full_start, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter("--full-start must be YYYY-MM-DD") from None
    profile = get_profile(account_type)
    exempt = profile.registered and profile.effective_us_withholding() == 0.0
    compare = AccountType.TFSA if exempt else AccountType.RRSP
    lab_settings = lab.LabSettings(
        account=account_type,
        compare_account=None if compare == account_type else compare,
        cost_model=RegisteredAccountCostModel(
            churn_penalty_bps=settings.churn_penalty_bps,
            fx_conversion_bps=settings.fx_conversion_bps,
            assumed_us_dividend_yield=settings.us_dividend_yield_assumption,
        ),
        base_config=replace(
            RegisteredStrategyConfig(eligibility=lab.LAB_ELIGIBILITY),
            annual_trade_budget=settings.annual_trade_budget,
            benchmark_symbol=settings.benchmark_symbol,
        ),
    )
    return lab_settings, start


def _format_lab_verdict(result) -> str:
    """Terminal summary: the recency-weighted verdict, best first."""
    from ibkr_trader.backtest.lab import recency_scores

    labels = {spec.name: spec.label for spec in result.specs}
    lines = [f"\nRecency-weighted CAGR edge over the couch potato ({result.account.upper()}):"]
    for name, score in sorted(recency_scores(result).items(), key=lambda kv: -kv[1]):
        lines.append(f"  {labels[name]:<28} {score * 100:+6.1f} pts/yr")
    lines.append(f"Universe: {result.universe_label}")
    if result.coverage is not None:
        lines.append(
            f"  {result.coverage.ratio:.0%} of index member-days priced; "
            f"{len(result.coverage.unpriced)} membership span(s) unpriced"
        )
        if result.coverage.pending:
            lines.append(
                f"  backfill in progress: {len(result.coverage.pending)} span(s) not priced "
                "yet — results are provisional (`ibkr-trader ingest index-prices`, or `serve`)"
            )
    return "\n".join(lines)


def _print_backtest_result(result, account: str) -> None:
    m = result.metrics
    window = f"{result.start:%Y-%m-%d}→{result.end:%Y-%m-%d}"
    typer.echo(f"\n{result.strategy}  ·  account={account}  ·  {window}")
    start_v = m.get("start_value_cad", 0.0)
    end_v = m.get("end_value_cad", 0.0)
    bench_v = m.get("benchmark_end_value_cad")
    typer.echo(
        f"  If you'd followed this model: ${start_v:,.0f} → ${end_v:,.0f} CAD "
        f"({m.get('total_return', 0) * 100:+.1f}%)"
    )
    if bench_v is not None:
        typer.echo(
            f"  Buy-and-hold {result.params.get('benchmark', '?')}: ${bench_v:,.0f} CAD "
            f"({m.get('benchmark_total_return', 0) * 100:+.1f}%)  ·  "
            f"excess {m.get('excess_return', 0) * 100:+.1f}%"
        )
    typer.echo(
        f"  CAGR {m.get('cagr', 0) * 100:.1f}%  ·  Sharpe {m.get('sharpe', 0):.2f}  ·  "
        f"Sortino {m.get('sortino', 0):.2f}  ·  max DD {m.get('max_drawdown', 0) * 100:.1f}%"
    )
    typer.echo(
        f"  {result.trades} trades ({m.get('trades_per_year', 0):.1f}/yr)  ·  "
        f"costs ${result.costs_cad:,.0f}  ·  FX conversion ${result.fx_cost_cad:,.0f}  ·  "
        f"US-dividend tax ${result.tax_cad:,.0f} CAD"
    )
    universe = result.params.get("universe", {})
    if universe.get("survivorship") == "curated-current":
        typer.echo(
            "  WARNING: curated-current universe is survivorship-biased; absolute returns "
            "are upper bounds."
        )


@snapshot_app.command("run")
def snapshot_run(
    strategy: str | None = typer.Option(None, help="one allocator (default: all that resolve)"),
    all_strategies: bool = typer.Option(False, "--all", help="snapshot all resolvable allocators"),
    asof: str = typer.Option("", help="YYYY-MM-DD; only today/one-day retry is allowed"),
):
    """Record target weights now; historical backfills are deliberately refused."""
    from datetime import datetime

    from ibkr_trader.backtest.snapshot import STALE_BAR_DAYS, run_snapshots
    from ibkr_trader.db.session import get_session

    if strategy and all_strategies:
        raise typer.BadParameter("use either --strategy or --all, not both")
    try:
        day = datetime.strptime(asof, "%Y-%m-%d").date() if asof else None
    except ValueError:
        raise typer.BadParameter("--asof must be YYYY-MM-DD") from None
    try:
        with get_session() as session:
            result = run_snapshots(session, strategies=[strategy] if strategy else None, asof=day)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if result.stale_days > STALE_BAR_DAYS:
        typer.echo(
            f"WARNING: latest daily bar is {result.latest_bar_date} "
            f"({result.stale_days} days stale); run ingestion first",
            err=True,
        )
    for name, reason in result.skipped.items():
        typer.echo(f"warning: skipped {name}: {reason}", err=True)
    for symbol, reason in result.invalid.items():
        typer.echo(f"warning: left out {symbol}, its bars failed validation: {reason}", err=True)
    typer.echo(
        f"saved {len(result.snapshots)} forward snapshot(s) for {result.snapshots[0].ts:%Y-%m-%d}"
        if result.snapshots
        else "no strategies resolved"
    )


@snapshot_app.command("report")
def snapshot_report(
    horizon_months: int = typer.Option(1, min=1, help="realization horizon in calendar months"),
):
    """Report mature forward returns after approximate turnover costs, versus XEQT."""
    from ibkr_trader.backtest.snapshot import build_snapshot_report
    from ibkr_trader.db.session import get_session

    try:
        with get_session() as session:
            rows = build_snapshot_report(session, horizon_months=horizon_months)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if not rows:
        typer.echo(f"no snapshots have matured for the {horizon_months}-month horizon")
        return
    typer.echo(f"forward shadow · {horizon_months}-month realized CAD return vs XEQT, after costs")
    for row in rows:
        typer.echo(
            f"  {row.strategy}: mean excess {row.mean_excess * 100:+.1f}% · "
            f"hit rate {row.hit_rate * 100:.0f}% · {row.n_snapshots} snapshot(s)"
        )


@backtest_app.command("oos")
def backtest_oos(
    end: str = typer.Option(..., help="dataset window end YYYY-MM-DD (labels stop 12m earlier)"),
    start: str = typer.Option("2015-01-01", help="dataset window start YYYY-MM-DD"),
    sim_start: str = typer.Option(
        "2021-08-01",
        help="simulation bar-load start YYYY-MM-DD (USDCAD coverage starts 2003-09-17; "
        "owner policy floor for decisions is 2010)",
    ),
    universe: str = typer.Option("sp500+ipos", help=_MODEL_UNIVERSE_HELP),
    symbols: str = typer.Option("", help="comma-separated symbols (overrides --universe)"),
    account: str = typer.Option("", help="rrsp|tfsa|fhsa|lira|nonreg (default: config)"),
    start_capital: float = typer.Option(100_000.0, help="starting capital (CAD)"),
    seed: int = typer.Option(42, help="random seed for LightGBM/ridge"),
    test_size: int = typer.Option(6, help="months per walk-forward test block"),
    min_train: int = typer.Option(24, help="months of history before the first test block"),
    min_history_days: list[int] = typer.Option(
        [252],
        min=1,
        help=_HOLDING_FLOOR_HELP + "; repeat it to compare floors on one set of fold models",
    ),
    no_persist: bool = typer.Option(False, "--no-persist", help="don't write backtest_runs rows"),
):
    """Per-fold out-of-sample backtest — the honest number. Trains one model per walk-forward
    fold in memory (never the deployed artifact) so every decision comes from a model that
    never saw its own test months, then runs the baselines over the identical decision dates."""
    from datetime import UTC, datetime

    from ibkr_trader.accounts import AccountType
    from ibkr_trader.backtest.costs import RegisteredAccountCostModel
    from ibkr_trader.backtest.oos import run_oos_backtests
    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session

    settings = get_settings()
    account_type = AccountType((account or settings.default_account).lower())
    spec = _model_universe(universe, symbols)

    start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    end_dt = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC)
    sim_start_dt = datetime.strptime(sim_start, "%Y-%m-%d").replace(tzinfo=UTC)
    floors = sorted(set(min_history_days))
    configs = _holding_floor_configs(settings, account_type, start_capital, floors)
    cost_model = RegisteredAccountCostModel(
        churn_penalty_bps=settings.churn_penalty_bps,
        fx_conversion_bps=settings.fx_conversion_bps,
        assumed_us_dividend_yield=settings.us_dividend_yield_assumption,
    )

    try:
        with get_session() as session:
            runs = run_oos_backtests(
                session,
                spec,
                start_dt,
                end_dt,
                configs=configs,
                sim_start=sim_start_dt,
                cost_model=cost_model,
                seed=seed,
                test_size=test_size,
                min_train=min_train,
                persist=not no_persist,
            )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    for floor, oos in zip(floors, runs, strict=True):
        typer.echo(
            f"\nper-fold OOS backtest · holding floor {floor}d · {oos.n_folds} folds · "
            f"decisions {oos.eval_start} → {oos.test_end} · every decision from a model that "
            f"never saw its own test months"
        )
        for result in oos.results:
            _print_backtest_result(result, account_type.value)


def _holding_floor_configs(
    settings: "Settings", account: "AccountType", start_capital: float, floors: list[int]
) -> "list[RegisteredStrategyConfig]":
    """One ``RegisteredStrategyConfig`` per holding floor, identical in everything else."""
    from ibkr_trader.backtest.engine import RegisteredStrategyConfig
    from ibkr_trader.signals.eligibility import EligibilityLimits

    return [
        RegisteredStrategyConfig(
            account=account,
            start_capital=start_capital,
            annual_trade_budget=settings.annual_trade_budget,
            rebalance_band=settings.rebalance_band,
            benchmark_symbol=settings.benchmark_symbol,
            eligibility=EligibilityLimits(min_history_days=floor),
        )
        for floor in floors
    ]


@backtest_app.command("factor-report")
def backtest_factor_report(
    run_id: int | None = typer.Option(
        None, help="persisted ml_lt_oos/ml_lt_ridge_oos run (default: latest with predictions)"
    ),
    output_dir: str = typer.Option(
        "", help="optional local directory for an HTML summary and PNG tear sheet"
    ),
    max_loss: float = typer.Option(
        0.35, min=0.0, max=1.0, help="maximum factor rows Alphalens may drop"
    ),
):
    """Diagnose persisted fold-OOS scores with IC decay, quantiles, and turnover."""
    from pathlib import Path

    from ibkr_trader.backtest.factor_report import generate_factor_report
    from ibkr_trader.db.session import get_session

    try:
        with get_session() as session:
            report = generate_factor_report(
                session,
                run_id,
                max_loss=max_loss,
                output_dir=Path(output_dir) if output_dir else None,
            )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    metadata = report["metadata"]
    dropped = report["diagnostics"]
    typer.echo(
        f"\nOOS factor report · run {metadata['run_id']} · {metadata['strategy']} · "
        f"{dropped['clean_rows']}/{dropped['input_rows']} rows retained"
    )
    typer.echo(
        "  returns: native-currency close-to-close research diagnostic; portfolio promotion "
        "still uses the CAD/total-return after-cost engine"
    )
    for title, key in (
        ("mean rank IC and decay", "mean_ic"),
        ("mean return by factor quantile", "quantile_returns"),
        ("quantile shape", "quantile_diagnostics"),
        ("quantile turnover (monthly factor observations)", "turnover"),
    ):
        typer.echo(f"\n{title}")
        typer.echo(report[key].to_string(float_format=lambda value: f"{value:+.4f}"))
    for artifact in report["artifacts"]:
        typer.echo(f"\nsaved: {artifact}")


@backtest_app.command("compare")
def backtest_compare(
    strategy: str | None = typer.Option(None, help="filter to one strategy (default: all)"),
    sort_by: str = typer.Option("sharpe", help="metric key from metrics JSON to rank by"),
    ascending: bool = typer.Option(False, "--ascending", help="worst-first (e.g. max_drawdown)"),
    limit: int = typer.Option(0, help="max rows to show (0 = all)"),
):
    """Rank persisted backtest_runs by a metric — the model leaderboard."""
    from ibkr_trader.backtest.compare import compare_runs
    from ibkr_trader.db.session import get_session

    with get_session() as session:
        runs = compare_runs(
            session,
            strategy=strategy,
            sort_by=sort_by,
            descending=not ascending,
            limit=limit or None,
        )
    if not runs:
        typer.echo("no backtest runs found")
        return

    def cell(value: object, places: int = 3) -> str:
        return f"{value:.{places}f}" if isinstance(value, int | float) else "-"

    header = (
        f"{'#':>2}  {'strategy':<22} {'ver':<5} {'horizon':<8} {'window':<23}"
        f" {'sharpe':>8} {'max_dd':>8} {'cagr':>8} {'days':>6}"
    )
    typer.echo(f"ranked by {sort_by} ({'asc' if ascending else 'desc'}), {len(runs)} run(s)")
    typer.echo(header)
    typer.echo("-" * len(header))
    for rank, run in enumerate(runs, start=1):
        params = run.params or {}
        metrics = run.metrics or {}
        window = f"{run.start:%Y-%m-%d}→{run.end:%Y-%m-%d}"
        typer.echo(
            f"{rank:>2}  {run.strategy[:22]:<22}"
            f" {str(params.get('model_version', '-')):<5}"
            f" {str(params.get('horizon', '-')):<8} {window:<23}"
            f" {cell(metrics.get('sharpe')):>8} {cell(metrics.get('max_drawdown')):>8}"
            f" {cell(metrics.get('cagr')):>8} {cell(metrics.get('n_days'), 0):>6}"
        )
    typer.echo(
        "\nNOTE: curated-current universes are survivorship-biased; absolute excess returns "
        "are upper bounds. Compare strategies only on the identical universe."
    )


@train_app.command("run")
def train_run(
    start: str = typer.Option("2015-01-01", help="training window start YYYY-MM-DD"),
    end: str = typer.Option(..., help="training window end YYYY-MM-DD (labels stop 12m earlier)"),
    universe: str = typer.Option("sp500+ipos", help=_MODEL_UNIVERSE_HELP),
    symbols: str = typer.Option("", help="comma-separated symbols (overrides --universe)"),
    models_dir: str = typer.Option("models", help="artifact root (models/ml_lt/<version>/)"),
    seed: int = typer.Option(42, help="random seed for LightGBM/ridge"),
    test_size: int = typer.Option(6, help="months per walk-forward test block"),
    min_train: int = typer.Option(24, help="months of history before the first test block"),
    min_history_days: int = typer.Option(
        1,
        min=1,
        help="minimum as-of listing history in trading days for a training row (default 1: "
        "fresh IPOs and spinoffs are learned from; holding them is the backtest's floor)",
    ),
    search: TrainSearch = typer.Option(
        TrainSearch.optuna, help="capacity search strategy (optuna is deterministic TPE)"
    ),
    n_trials: int = typer.Option(50, min=1, help="Optuna trial budget (ignored by grid)"),
    track_mlflow: bool = typer.Option(
        False,
        "--track-mlflow",
        help="project metadata into a local MLflow file store (needs [tracking])",
    ),
    mlflow_dir: str = typer.Option("mlruns", help="local MLflow store used with --track-mlflow"),
):
    """Build the supervised dataset, walk-forward validate (LightGBM + linear floor), fit the
    final model and write a versioned artifact under models/ml_lt/."""
    from datetime import UTC, datetime
    from pathlib import Path

    from ibkr_trader.db.session import get_session
    from ibkr_trader.signals.eligibility import EligibilityLimits
    from ibkr_trader.signals.tracking import log_training_run
    from ibkr_trader.signals.train import train_from_db

    start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    end_dt = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC)
    spec = _model_universe(universe, symbols)  # a bad --universe fails before any DB work
    try:
        with get_session() as session:
            result = train_from_db(
                session,
                spec,
                start_dt,
                end_dt,
                models_dir=Path(models_dir),
                seed=seed,
                test_size=test_size,
                min_train=min_train,
                limits=EligibilityLimits(min_history_days=min_history_days),
                search=search.value,
                n_trials=n_trials,
            )
        tracking_run = (
            log_training_run(result.artifact_dir, Path(mlflow_dir)) if track_mlflow else None
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    _print_train_summary(result.metadata)
    typer.echo(f"\nartifact: {result.artifact_dir}")
    if tracking_run is not None:
        typer.echo(f"MLflow: run {tracking_run.run_id} · local store {tracking_run.tracking_uri}")


@train_app.command("report")
def train_report(
    models_dir: str = typer.Option("models", help="artifact root (models/ml_lt/<version>/)"),
):
    """Print the latest trained artifact's metadata and walk-forward ICs."""
    from pathlib import Path

    from ibkr_trader.signals.train import load_latest_metadata

    try:
        metadata = load_latest_metadata(Path(models_dir))
    except FileNotFoundError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    _print_train_summary(metadata)


def _print_train_summary(metadata: dict) -> None:
    window = metadata.get("train_window", {})
    dates = window.get("dataset_dates", ["?", "?"])
    typer.echo(
        f"\n{metadata.get('model')} {metadata.get('version')}  ·  "
        f"feature set v{metadata.get('feature_set_version')}  ·  "
        f"created {metadata.get('created_at', '?')[:19]}"
    )
    typer.echo(f"  label: {metadata.get('label', {}).get('spec', '?')}")
    universe = metadata.get("universe", {})
    typer.echo(
        f"  dataset: {window.get('n_rows', '?')} rows · {window.get('n_dates', '?')} rebalance "
        f"dates ({dates[0]}→{dates[1]}) · {universe.get('n_symbols', '?')} symbols "
        f"(hash {universe.get('sha256_16', '?')})"
    )
    survivorship = universe.get("survivorship", "curated-current")
    coverage = universe.get("coverage_ratio")
    typer.echo(
        f"  universe: {survivorship}"
        + (f" · {coverage * 100:.0f}% of index member-days priced" if coverage is not None else "")
        + f" · {metadata.get('label', {}).get('censored_rows', 0)} right-censored label(s)"
    )
    ipos = universe.get("ipo_cohort")
    if ipos is not None:
        pending = ipos.get("pending_listings", 0)
        typer.echo(
            f"  ipo cohort: {ipos['instruments']} priced listing(s) · "
            f"{ipos['unpriced_listings']} no free source could price · {pending} not priced yet"
        )
        if pending:
            typer.echo(
                "  WARNING: unpriced-yet listings are mostly delisted names awaiting Tiingo "
                "budget; until they are priced the IPO cohort leans towards survivors"
            )
    if survivorship == "curated-current":
        typer.echo("  WARNING: curated-current universe is survivorship-biased")

    validation = metadata.get("validation", {})
    folds = validation.get("folds", [])
    model_names = sorted(validation.get("overall_ic", {}))

    def ic_cell(ic: dict | None) -> str:
        if not ic or ic.get("mean") is None:
            return f"{'-':>16}"
        return f"{ic['mean']:+.3f} ±{ic['std']:.3f} ({ic['n_dates']:>2})"

    header = f"  {'fold':<4} {'train':<23} {'test':<23}" + "".join(
        f" {name:>18}" for name in model_names
    )
    typer.echo(
        f"  walk-forward ({validation.get('scheme', '?')}, "
        f"purge {validation.get('purge_months', '?')}m):"
    )
    typer.echo(header)
    for fold in folds:
        train_w = "→".join(fold.get("train", ["?", "?"]))
        test_w = "→".join(fold.get("test", ["?", "?"]))
        cells = "".join(f" {ic_cell(fold.get('ic', {}).get(name)):>18}" for name in model_names)
        typer.echo(f"  {fold.get('fold_id', '?'):<4} {train_w:<23} {test_w:<23}{cells}")
    for name in model_names:
        overall = validation.get("overall_ic", {}).get(name) or {}
        typer.echo(f"  overall {name}: {ic_cell(overall).strip()} mean ±std across test dates")
    search = metadata.get("lgbm_search") or {}
    if search:
        detail = f" · {search.get('duration_seconds', 0.0):.1f}s"
        if search.get("method") == "optuna":
            detail += (
                f" · {search.get('completed_count', '?')} completed / "
                f"{search.get('pruned_count', '?')} pruned"
            )
        typer.echo(f"  parameter search: {search.get('method', '?')}{detail}")
    typer.echo(f"  {metadata.get('note', '')}")


def _archive_store():
    """The configured backend, with config errors surfaced as clean CLI failures."""
    from data_lake.archive import store_from_settings

    try:
        return store_from_settings()
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None


def _parse_date(value: str, option: str):
    from datetime import datetime

    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter(f"{option} must be YYYY-MM-DD") from None


def _print_query_result(connection, *, csv_output: bool) -> None:
    columns = [item[0] for item in connection.description or []]
    rows = connection.fetchall()
    if csv_output:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)
        return
    display_rows = [["NULL" if value is None else str(value) for value in row] for row in rows]
    widths = [
        max(len(str(column)), *(len(row[index]) for row in display_rows))
        for index, column in enumerate(columns)
    ]
    typer.echo(" | ".join(str(column).ljust(widths[index]) for index, column in enumerate(columns)))
    typer.echo("-+-".join("-" * width for width in widths))
    for row in display_rows:
        typer.echo(" | ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


@archive_app.command("query")
def archive_query(
    sql: str = typer.Argument(..., help="one read-only SELECT statement"),
    csv_output: bool = typer.Option(False, "--csv", help="emit CSV with a header"),
):
    """Run one research-only SELECT against the bars and raw_payloads archive views."""
    from data_lake.archive.lens import connect_lens

    from ibkr_trader.config import get_settings

    if not sql.lstrip().lower().startswith(("select", "with")):
        typer.echo("error: archive query accepts one SELECT statement only", err=True)
        raise typer.Exit(code=1)

    connection = None
    try:
        connection = connect_lens(get_settings())
        duckdb_module = __import__("duckdb")
        statements = connection.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb_module.StatementType.SELECT:
            raise ValueError("archive query accepts one SELECT statement only")
        connection.execute(sql)
        _print_query_result(connection, csv_output=csv_output)
    except Exception as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        if connection is not None:
            connection.close()


@archive_app.command("bars")
def archive_bars(
    older_than_days: int = typer.Option(
        None,
        min=0,
        help="only archive bars older than this [default: ARCHIVE_BARS_OLDER_THAN_DAYS]",
    ),
    bar_size: list[str] = typer.Option(
        [], help='bar sizes to archive, e.g. "1 min" (default: every size except "1 day")'
    ),
):
    """Upload old intraday bars as Parquet, verify the upload, then delete the local rows.
    Daily bars never leave Postgres — they are the training/backtest input."""
    from data_lake.archive import archive_price_bars

    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session

    # Falls back to the setting the `serve` job uses, so a manual drain and the scheduled run
    # apply the same hot/cold boundary instead of quietly disagreeing about it.
    if older_than_days is None:
        older_than_days = get_settings().archive_bars_older_than_days
    store = _archive_store()
    try:
        with get_session() as session:
            result = archive_price_bars(
                session, store, older_than_days=older_than_days, bar_sizes=bar_size or None
            )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    for key, count in result.objects.items():
        typer.echo(f"  {key} ← {count} bars")
    typer.echo(f"archived {result.rows_archived} bars → deleted {result.rows_removed} local rows")


@archive_app.command("raw")
def archive_raw(
    min_age_days: int = typer.Option(
        None,
        min=0,
        help="fetched_at grace before a scored raw blob is offloaded "
        "[default: ARCHIVE_RAW_MIN_AGE_DAYS]",
    ),
):
    """Upload scored raw provider payloads (news/social) as Parquet, verify, then NULL them
    locally. The rows themselves (title, body, sentiment, hashed author) stay in Postgres."""
    from data_lake.archive import archive_raw_payloads

    from ibkr_trader.config import get_settings
    from ibkr_trader.db.session import get_session

    # Same reason as `archive bars`: one source of truth for the window.
    if min_age_days is None:
        min_age_days = get_settings().archive_raw_min_age_days
    store = _archive_store()
    try:
        with get_session() as session:
            result = archive_raw_payloads(session, store, min_age_days=min_age_days)
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    for key, count in result.objects.items():
        typer.echo(f"  {key} ← {count} payloads")
    typer.echo(f"archived {result.rows_archived} payloads → NULLed {result.rows_removed} local")


@archive_app.command("restore-bars")
def archive_restore_bars(
    start: str = typer.Option(..., help="restore window start YYYY-MM-DD"),
    end: str = typer.Option(..., help="restore window end YYYY-MM-DD"),
    bar_size: list[str] = typer.Option([], help="bar sizes to restore (default: all archived)"),
):
    """Pull archived bars for a date range back into Postgres (idempotent), e.g. before
    training an intraday model — the trainer itself stays DB-only."""
    from data_lake.archive import restore_price_bars

    from ibkr_trader.db.session import get_session

    store = _archive_store()
    try:
        with get_session() as session:
            count = restore_price_bars(
                session,
                store,
                start=_parse_date(start, "--start"),
                end=_parse_date(end, "--end"),
                bar_sizes=bar_size or None,
            )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"restored {count} bars")


@archive_app.command("restore-raw")
def archive_restore_raw(
    start: str = typer.Option(..., help="restore window start YYYY-MM-DD"),
    end: str = typer.Option(..., help="restore window end YYYY-MM-DD"),
):
    """Refill NULLed raw payloads from the archive for reprocessing (idempotent; never
    overwrites a populated payload, never inserts rows)."""
    from data_lake.archive import restore_raw_payloads

    from ibkr_trader.db.session import get_session

    store = _archive_store()
    try:
        with get_session() as session:
            counts = restore_raw_payloads(
                session, store, start=_parse_date(start, "--start"), end=_parse_date(end, "--end")
            )
    except (RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    for table, count in counts.items():
        typer.echo(f"  {table}: refilled {count} payloads")


@archive_app.command("status")
def archive_status():
    """List archived data objects and their sizes (catalog metadata is shown by `catalog`)."""
    from data_lake.archive.catalog import CATALOG_PREFIX

    try:
        objects = [
            obj for obj in _archive_store().list_objects() if not obj.key.startswith(CATALOG_PREFIX)
        ]
    except Exception as exc:  # backend/network problems should print, not traceback
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if not objects:
        typer.echo("archive is empty")
        return
    total = sum(obj.size for obj in objects)
    for obj in objects:
        typer.echo(f"  {obj.size / 1_048_576:>9.2f} MiB  {obj.key}")
    typer.echo(f"{len(objects)} object(s), {total / 1_048_576:.2f} MiB total")


@archive_app.command("catalog")
def archive_catalog(
    rebuild: bool = typer.Option(
        False, "--rebuild", help="recompute manifests by scanning every archived partition"
    ),
):
    """Show the self-describing catalog: per dataset, its natural key, row count, and span.

    ``--rebuild`` re-reads every partition to regenerate the manifests (needs the [archive]
    extra) — use it to backfill a bucket archived before catalogging, or after a manual change.
    """
    from data_lake.archive.catalog import load_catalog, rebuild_catalog

    store = _archive_store()
    try:
        catalog = rebuild_catalog(store) if rebuild else load_catalog(store)
    except Exception as exc:  # backend/network/parse problems should print, not traceback
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if not catalog:
        hint = "" if rebuild else " (run with --rebuild if the bucket predates catalogging)"
        typer.echo(f"catalog is empty{hint}")
        return
    for name, manifest in sorted(catalog.items()):
        if manifest.min_ts and manifest.max_ts:
            span = f"{manifest.min_ts:%Y-%m-%d} → {manifest.max_ts:%Y-%m-%d}"
        else:
            span = "—"
        typer.echo(
            f"{name}: {manifest.total_rows} rows in {len(manifest.partitions)} partition(s), "
            f"{span}  key={'+'.join(manifest.key_columns)}"
        )


@app.command("score-sentiment")
def score_sentiment_command():
    """Score every unscored news/social row with the configured model.

    Scoring marks a row consumed, which lets the prune job drop its raw payload.
    """
    from ibkr_trader.scheduler import run_sentiment_scoring

    counts = run_sentiment_scoring()
    typer.echo(f"scored {counts}")


@sentiment_app.command("download")
def sentiment_download():
    """Download ProsusAI/finbert into the local Hugging Face cache."""
    from ibkr_trader.signals.finbert import download_model

    try:
        download_model()
    except (OSError, RuntimeError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo("FinBERT model cached and ready")


@sentiment_app.command("rescore")
def sentiment_rescore(
    model: str = typer.Option("finbert", help="target model: finbert or vader"),
    limit: int | None = typer.Option(None, min=1, help="maximum rows across both tables"),
):
    """Re-score stored rows not already produced by the selected model."""
    from ibkr_trader.db.session import get_session
    from ibkr_trader.signals.sentiment import SentimentModel, rescore

    normalized = model.lower()
    if normalized not in {"vader", "finbert"}:
        raise typer.BadParameter("must be vader or finbert", param_hint="--model")
    try:
        with get_session() as session:
            counts = rescore(session, model=cast(SentimentModel, normalized), limit=limit)
    except RuntimeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"rescored {sum(counts.values())} rows with {normalized}: {counts}")


@app.command()
def report(
    output: Path = typer.Option(
        Path("report.html"), "--output", "-o", help="path to write the HTML report to"
    ),
    rebase: bool | None = typer.Option(
        None,
        "--rebase/--no-rebase",
        help="rebase each curve to 100 at its first point (default: on when >1 series overlays)",
    ),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="open the report in the default browser when done"
    ),
):
    """Render persisted backtest_runs to a self-contained static HTML report — leaderboard plus
    interactive Plotly equity/drawdown charts, no server. Runs briefly and exits (nothing stays
    resident), so it's laptop-friendly. Needs the report extra (uv sync --extra report).

    Run new backtests with `ibkr-trader backtest run`, then regenerate this to view them.
    """
    import importlib.util
    import webbrowser

    if importlib.util.find_spec("plotly") is None:
        typer.echo("error: plotly is not installed — run `uv sync --extra report`", err=True)
        raise typer.Exit(code=1)

    from ibkr_trader.dashboard.report import build_report_from_db
    from ibkr_trader.db.session import get_session

    with get_session() as session:
        html = build_report_from_db(session, rebased=rebase)
    output.write_text(html, encoding="utf-8")
    typer.echo(f"wrote {output}")
    if open_browser:
        webbrowser.open(output.resolve().as_uri())


@app.command()
def ui(
    port: int | None = typer.Option(
        None, min=1, max=65535, help="loopback port (default: UI_PORT from .env, else 8001)"
    ),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="open the UI in the default browser once it answers"
    ),
    exit_with_pid: int | None = typer.Option(
        None,
        "--exit-with-pid",
        min=1,
        help="stop when this process ends (scripts/ui-task.py passes its launcher's PID)",
    ),
):
    """Serve the local UI — backtest/model comparison, Questrade order recommendations and
    paper (forward-shadow) decisions — on 127.0.0.1 until Ctrl-C or the terminal closes.

    Nothing stays resident and nothing transmits an order. Needs the ui extra
    (`uv sync --extra ui`) and a built frontend (`python scripts/ui-task.py` builds it).
    `--exit-with-pid` is what makes "until the terminal closes" true under the VS Code
    task, whose terminal close never reaches this process (web/lifetime.py says why).
    """
    import importlib.util
    import threading
    import webbrowser

    if importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("uvicorn") is None:
        typer.echo("error: fastapi/uvicorn are not installed — run `uv sync --extra ui`", err=True)
        raise typer.Exit(code=1)

    import uvicorn

    from ibkr_trader.config import get_settings
    from ibkr_trader.web.app import FRONTEND_DIST, create_app

    port = port or get_settings().ui_port
    url = f"http://127.0.0.1:{port}/"
    if not (FRONTEND_DIST / "index.html").is_file():
        typer.echo(f"warning: {FRONTEND_DIST} is not built; {url} will say how to build it")
    typer.echo(f"ibkr-trader UI at {url} — Ctrl-C or close the terminal to stop")
    if open_browser:
        threading.Timer(1.5, webbrowser.open, [url]).start()
    server = uvicorn.Server(
        uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning")
    )
    if exit_with_pid:
        from ibkr_trader.web.lifetime import watch_process

        watch_process(exit_with_pid, lambda: setattr(server, "should_exit", True))
    server.run()


@app.command()
def serve(
    migrate: bool = typer.Option(
        False,
        "--migrate",
        help="run `alembic upgrade head` once the database answers, before any job starts "
        "(the deployed container passes this; a failed migration exits non-zero)",
    ),
):
    """Long-running mode: APScheduler jobs for periodic ingestion, scoring and raw pruning.

    Polls social posts / Finnhub news / NewsAPI / Google Trends on the cadence in Settings, backfills
    Finnhub news history to the free-tier floor, scores unscored rows, and drops the ``raw``
    blob on rows already sentiment-scored. No trading loop — that stays out until backtests +
    paper validation justify it. Blocks; Ctrl-C to stop.

    Waits for the database before the startup jobs fire, and records every job's outcome to the
    health artifact — check it with `ibkr-trader health`, since a failing job is deliberately
    not fatal here and will not stand out in the log.
    """
    from ibkr_trader.scheduler import serve as run_scheduler

    run_scheduler(migrate=migrate)


@app.command("run-job")
def run_job(
    label: str = typer.Argument("", help="a `serve` job's health label; omit to list them"),
):
    """Run one `serve` job once, now, in this process — what the scheduler would have run.

    For a machine whose scheduler is down, or a job you do not want to wait a cadence for.
    The job raises rather than being swallowed: a failure exits 1 with its error. It does
    not touch the health artifact, which describes the scheduler and not this run.
    """
    from ibkr_trader.scheduler import job_catalog

    jobs = job_catalog()
    if not label:
        for name in sorted(jobs):
            typer.echo(name)
        return
    job = jobs.get(label)
    if job is None:
        raise typer.BadParameter(f"no job {label!r}; one of: {', '.join(sorted(jobs))}")
    result = job()
    typer.echo(f"{label}: {result}")


@app.command("notify-test")
def notify_test():
    """Send one test push through ntfy, to confirm gateway login alerts reach your phone."""
    from ibkr_trader.config import get_settings
    from ibkr_trader.gateway_watch import send_ntfy

    settings = get_settings()
    if not settings.ntfy_topic:
        typer.echo("NTFY_TOPIC is not set in .env; gateway alerts cannot be sent.", err=True)
        raise typer.Exit(code=1)
    sent = send_ntfy(
        settings.ntfy_server,
        settings.ntfy_topic,
        "ibkr-trader test",
        "Gateway login alerts will arrive here.",
        priority="default",
    )
    if not sent:
        typer.echo(f"FAILED: could not reach {settings.ntfy_server} (see log)", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"sent to {settings.ntfy_server}; check your phone")


def _health_stamp(value) -> str:
    """`2026-08-04T22:28:45.608831+00:00` -> `2026-08-04 22:28:45` (the column is 20 wide)."""
    from datetime import datetime

    if not value:
        return "never"
    try:
        return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(value)[:19]


def _health_table(jobs: dict, ignored: set[str], now) -> tuple[list[str], list[str]]:
    """`health`'s table, then each unhealthy job's error in full; and the unhealthy jobs.

    The table's column cuts an error at 70 characters, which once left only
    `EndpointConnectionError: Could not connect to the endpoint URL: "http:` -- the host it
    could not reach cut off, in the one line the collectors' log keeps of it. So each
    unhealthy job's error is said again below the table, whole.
    """
    from ibkr_trader import job_health

    lines = [
        f"{'job':<18}{'status':<20}{'last success':<21}{'last wrote':<21}"
        f"{'runs':>6}{'fails':>7}  last result/error"
    ]
    unhealthy: list[str] = []
    for name, entry in sorted(jobs.items()):
        status = job_health.status_for(entry, now=now)
        healthy = status in job_health.HEALTHY
        if not healthy and name not in ignored:
            unhealthy.append(name)
        detail = entry.get("last_error") or entry.get("last_result") or ""
        mark = " (ignored)" if name in ignored and not healthy else ""
        lines.append(
            f"{name:<18}{status + mark:<20}{_health_stamp(entry.get('last_success')):<21}"
            f"{_health_stamp(entry.get('last_wrote')):<21}"
            f"{entry.get('runs', 0):>6}{entry.get('failures', 0):>7}  {str(detail)[:70]}"
        )
    lines += [
        f"{name} error: {jobs[name]['last_error']}"
        for name in unhealthy
        if jobs[name].get("last_error")
    ]
    return lines, unhealthy


@app.command()
def health(
    artifact: str = typer.Option("", help="health artifact path (default: from Settings)"),
    ignore: list[str] = typer.Option(
        [], "--ignore", help="job name to exclude from the exit code (repeatable)"
    ),
    as_json: bool = typer.Option(False, "--json", help="print the raw artifact instead"),
):
    """Report what each `serve` job last did — 'is ingestion actually pulling data?'.

    Reads the artifact `serve` writes after every job run. Exits 1 if any job is failing, stale
    or has never run, so it doubles as a check: a scheduler whose jobs all error still logs
    "executed successfully" per run, which is precisely how a dead pipeline went unnoticed for
    six days. A job not yet due long enough to judge is `pending`, which passes. Use --ignore
    for a job that is known-broken and being tracked elsewhere.

    Read the "last wrote" column separately from "last success": a poll whose provider answers
    200 OK with an empty list succeeds forever while ingesting nothing, and only that column
    shows it. It is not part of the exit code — plenty of runs legitimately write zero rows.
    """
    import json
    from datetime import UTC, datetime

    from ibkr_trader import job_health
    from ibkr_trader.config import get_settings

    path = artifact or get_settings().scheduler_health_file
    try:
        payload = job_health.load_artifact(path)
    except (OSError, ValueError) as exc:
        typer.echo(f"error: cannot read the health artifact at {path}: {exc}", err=True)
        typer.echo("is `serve` running? it writes this file after each job.", err=True)
        raise typer.Exit(code=1) from None

    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        raise typer.Exit(code=0)

    jobs = payload.get("jobs", {})
    if not jobs:
        typer.echo(f"{path}: no jobs recorded yet")
        raise typer.Exit(code=1)

    ignored = {name.strip() for name in ignore if name.strip()}
    typer.echo(f"health artifact: {path} (written {payload.get('written_at', '?')})")
    lines, unhealthy = _health_table(jobs, ignored, datetime.now(UTC))
    for line in lines:
        typer.echo(line)

    if unhealthy:
        typer.echo(f"\nunhealthy: {', '.join(unhealthy)}", err=True)
        raise typer.Exit(code=1)
    typer.echo("\nall jobs healthy")


if __name__ == "__main__":
    app()

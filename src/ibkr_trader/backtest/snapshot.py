"""Forward-only strategy snapshots and realized-return reporting.

The snapshot path is deliberately DB-only. It records today's target weights before future
bars exist, then reports them only after their horizon has elapsed.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from pandera.errors import SchemaErrors
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ibkr_trader.backtest.costs import RegisteredAccountCostModel
from ibkr_trader.backtest.engine import (
    RegisteredStrategyConfig,
    Series,
    _build_candidates,
    _features_asof,
    _fx_to_cad,
    _load_series,
    load_instrument_series,
)
from ibkr_trader.db.models import Instrument, PriceBar, StrategySnapshot
from ibkr_trader.signals.eligibility import Candidate, screen
from ibkr_trader.signals.features import FEATURE_SET_VERSION, load_corporate_inputs
from ibkr_trader.signals.portfolio import available, get_allocator
from ibkr_trader.signals.schemas import format_schema_errors

MAX_BACKFILL_DAYS = 1
STALE_BAR_DAYS = 7
#: Calendar days of bars a decision loads: the margin ``signals.features`` gives its
#: 252-trading-day windows. Loading all history instead ran a 16 GB desktop out of memory,
#: and the paper job runs in a 1.5 GB container against a 768 MB database.
DECISION_LOOKBACK_DAYS = 550
#: Prefix of the paper loop's own monthly decisions (``paper.py``). They share this table
#: but are not the forward shadow's record, so they never stand in for its month.
PAPER_PREFIX = "paper:"


class SnapshotNotTaken(RuntimeError):
    """This month's forward snapshot was due but could not be taken honestly."""


@dataclass(frozen=True)
class SnapshotRunResult:
    snapshots: list[StrategySnapshot]
    skipped: dict[str, str]
    latest_bar_date: date
    stale_days: int
    #: Symbols left out of the universe because their bars failed validation, with why.
    invalid: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotOutcome:
    """One mature snapshot's realized CAD return over its horizon, net of turnover costs."""

    strategy: str
    asof: date
    horizon_end: date
    portfolio_return: float
    cost_return: float
    benchmark_return: float

    @property
    def excess(self) -> float:
        return self.portfolio_return - self.cost_return - self.benchmark_return


@dataclass(frozen=True)
class SnapshotReportRow:
    strategy: str
    horizon_months: int
    mean_excess: float
    hit_rate: float
    n_snapshots: int


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def _add_months(day: date, months: int) -> date:
    month_index = day.year * 12 + day.month - 1 + months
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    last_day = (next_month - timedelta(days=1)).day
    return date(year, month, min(day.day, last_day))


def assert_snapshot_date(asof: date, *, today: date | None = None) -> None:
    """Refuse historical snapshots; one day is allowed only for failed-job recovery."""
    today = today or datetime.now(tz=UTC).date()
    if asof > today:
        raise ValueError(f"snapshot date {asof} is in the future")
    if (today - asof).days > MAX_BACKFILL_DAYS:
        raise ValueError(
            f"refusing to backfill snapshot for {asof}; forward snapshots must be taken now "
            f"(maximum retry allowance: {MAX_BACKFILL_DAYS} day)"
        )


def _priced_instruments(session: Session) -> list[Instrument]:
    """Every instrument with bars. Instruments, not symbols: ``T`` is two companies."""
    return list(
        session.scalars(
            select(Instrument)
            .join(PriceBar, PriceBar.instrument_id == Instrument.id)
            .where(Instrument.sec_type != "CASH")
            .distinct()
            .order_by(Instrument.symbol, Instrument.id)
        )
    )


@dataclass(frozen=True)
class DecisionInputs:
    """Everything an allocator decides from at ``asof``, built from bars ≤ ``asof`` only."""

    universe: dict[int, Series]
    fx: Series | None
    eligible: list[Candidate]
    features: dict[int, dict[str, float]]
    latest_bar_date: date
    stale_days: int
    #: Symbols left out because their bars failed ``price_frame`` validation, with why.
    invalid: dict[str, str] = field(default_factory=dict)


def load_valid_universe(
    session: Session, instruments: list[Instrument], start: datetime, end: datetime
) -> tuple[dict[int, Series], dict[str, str]]:
    """Load each instrument's series, setting aside the ones whose bars fail validation.

    One malformed bar (a provider's partial or placeholder row) must not stop a decision
    over a thousand other names: the bad series is left out and reported, never repaired.
    """
    universe: dict[int, Series] = {}
    invalid: dict[str, str] = {}
    for instrument in instruments:
        try:
            series = load_instrument_series(session, instrument, start, end)
        except SchemaErrors as exc:
            invalid[instrument.symbol] = "; ".join(format_schema_errors(exc)[:3])
            continue
        if series is not None:
            universe[series.instrument_id] = series
    return universe, invalid


def decision_inputs(
    session: Session,
    asof: date,
    config: RegisteredStrategyConfig,
    *,
    lookback_days: int | None = None,
) -> DecisionInputs:
    """Load the universe, screen it and compute features as-of ``asof`` (the snapshot path).

    ``lookback_days`` bounds the bars loaded to that many calendar days before ``asof``; the
    default loads every bar ever stored, which for ~800 instruments is gigabytes of Python
    objects. A bounded load also caps ``history_days`` at the window, exactly as
    ``signals.features.build_daily_features`` does with its own buffer.
    """
    latest_ts = session.scalar(
        select(func.max(PriceBar.ts)).where(
            PriceBar.bar_size == "1 day", PriceBar.ts < _midnight(asof) + timedelta(days=1)
        )
    )
    if latest_ts is None:
        raise ValueError("no daily price bars found; run ingestion before snapshotting")
    latest_day = latest_ts.date()
    stale_days = (asof - latest_day).days

    instruments = _priced_instruments(session)
    start = (
        datetime(1900, 1, 1, tzinfo=UTC)
        if lookback_days is None
        else _midnight(asof - timedelta(days=lookback_days))
    )
    end = _midnight(asof) + timedelta(days=1) - timedelta(microseconds=1)
    universe, invalid = load_valid_universe(session, instruments, start, end)
    if not universe:
        raise ValueError("no usable adjusted or trade daily bars found")
    fx = _load_series(session, "USDCAD", start, end)
    candidates = _build_candidates(universe, fx, asof, config)
    screened = screen(candidates, config.eligibility)
    benchmark = next(
        (s for s in universe.values() if s.symbol.upper() == config.benchmark_symbol.upper()),
        None,
    )
    corporate = {iid: load_corporate_inputs(session, iid) for iid in universe}
    features = _features_asof(
        universe,
        screened.eligible_ids,
        asof,
        benchmark=benchmark,
        corporate=corporate,
    )
    return DecisionInputs(
        universe, fx, list(screened.eligible), features, latest_day, stale_days, invalid
    )


def upsert_snapshot(
    session: Session,
    *,
    strategy: str,
    asof: date,
    model_version: str,
    weights: dict[int, float],
    params: dict,
) -> StrategySnapshot:
    """Insert or overwrite the ``(strategy, asof)`` snapshot row."""
    snapshot_ts = _midnight(asof)
    row = session.scalar(
        select(StrategySnapshot).where(
            StrategySnapshot.strategy == strategy, StrategySnapshot.ts == snapshot_ts
        )
    )
    if row is None:
        row = StrategySnapshot(
            strategy=strategy,
            model_version=model_version,
            feature_set_version=FEATURE_SET_VERSION,
            ts=snapshot_ts,
            weights={},
            params={},
            created_at=datetime.now(tz=UTC),
        )
        session.add(row)
    row.model_version = model_version
    row.feature_set_version = FEATURE_SET_VERSION
    row.weights = {str(iid): weight for iid, weight in weights.items()}
    row.params = params
    return row


def run_snapshots(
    session: Session,
    *,
    strategies: list[str] | None = None,
    asof: date | None = None,
    today: date | None = None,
    config: RegisteredStrategyConfig | None = None,
) -> SnapshotRunResult:
    """Build and upsert forward target weights using only bars available by ``asof``."""
    today = today or datetime.now(tz=UTC).date()
    asof = asof or today
    assert_snapshot_date(asof, today=today)
    config = config or RegisteredStrategyConfig()
    inputs = decision_inputs(session, asof, config, lookback_days=DECISION_LOOKBACK_DAYS)

    names = strategies or available()
    saved: list[StrategySnapshot] = []
    skipped: dict[str, str] = {}
    for name in names:
        try:
            allocator = get_allocator(name)
            allocator.asof(asof)
            weights = allocator.allocate(inputs.eligible, inputs.features)
        except (KeyError, RuntimeError, FileNotFoundError, ValueError) as exc:
            if strategies is not None:
                raise ValueError(f"cannot resolve strategy {name!r}: {exc}") from exc
            skipped[name] = str(exc)
            continue
        params = {
            "benchmark": config.benchmark_symbol,
            "bar_asof": inputs.latest_bar_date.isoformat(),
            "eligible_names": len(inputs.eligible),
            "universe_names": len(inputs.universe),
            "invalid_series": sorted(inputs.invalid),
        }
        saved.append(
            upsert_snapshot(
                session,
                strategy=name,
                asof=asof,
                model_version=allocator.version,
                weights=weights,
                params=params,
            )
        )
    session.flush()
    return SnapshotRunResult(
        saved, skipped, inputs.latest_bar_date, inputs.stale_days, inputs.invalid
    )


def monthly_snapshot_due(session: Session, today: date) -> bool:
    """True while ``today``'s calendar month (UTC) has no forward snapshot yet."""
    taken = session.scalar(
        select(func.count())
        .select_from(StrategySnapshot)
        .where(
            StrategySnapshot.ts >= _midnight(today.replace(day=1)),
            StrategySnapshot.strategy.not_like(f"{PAPER_PREFIX}%"),
        )
    )
    return not taken


def take_monthly_snapshot(
    session: Session,
    *,
    today: date | None = None,
    config: RegisteredStrategyConfig | None = None,
) -> int:
    """Record every resolvable strategy once a month: the `serve` job's whole decision.

    Returns how many snapshots were saved, 0 when the month already has its own. Monthly
    is the evidence's unit, not a convenience: ``snapshot_outcomes`` charges turnover
    between consecutive snapshots and scores each one as a sample, so a tighter cadence
    would price these low-turnover strategies as daily rebalancers and fill the hit rate
    with overlapping windows.

    Raises ``SnapshotNotTaken`` after upserting when the bars are stale or nothing
    resolved. The caller's session must roll back on it, as ``get_session`` does, so a
    month is never recorded on prices the snapshot's date would misrepresent.
    """
    today = today or datetime.now(tz=UTC).date()
    if not monthly_snapshot_due(session, today):
        return 0
    result = run_snapshots(session, today=today, config=config)
    if result.stale_days > STALE_BAR_DAYS:
        raise SnapshotNotTaken(
            f"latest daily bar is {result.latest_bar_date} ({result.stale_days} days stale); "
            f"not recording {today:%Y-%m} on it"
        )
    if not result.snapshots:
        raise SnapshotNotTaken(f"no strategy resolved: {result.skipped}")
    return len(result.snapshots)


def _return_over_horizon(series: Series, fx: Series | None, start: date, end: date) -> float | None:
    indices = [i for i, day in enumerate(series.dates) if start < day <= end]
    if not indices:
        return None
    first, last = indices[0], indices[-1]
    first_cad = series.closes[first] * _fx_to_cad(series.currency, fx, series.dates[first])
    last_cad = series.closes[last] * _fx_to_cad(series.currency, fx, series.dates[last])
    return last_cad / first_cad - 1.0 if first_cad else None


def _snapshot_return(
    session: Session,
    snapshot: StrategySnapshot,
    horizon_end: date,
    *,
    fx: Series | None,
) -> tuple[float, dict[int, tuple[Series, float]]] | None:
    holdings: dict[int, tuple[Series, float]] = {}
    total = 0.0
    for raw_iid, weight in snapshot.weights.items():
        iid = int(raw_iid)
        instrument = session.get(Instrument, iid)
        if instrument is None:
            return None
        series = load_instrument_series(
            session, instrument, snapshot.ts, _midnight(horizon_end)
        )
        if series is None:
            return None
        realized = _return_over_horizon(series, fx, snapshot.ts.date(), horizon_end)
        if realized is None:
            return None
        total += float(weight) * realized
        holdings[iid] = (series, float(weight))
    return total, holdings


def _turnover_cost_return(
    snapshot: StrategySnapshot,
    previous: StrategySnapshot | None,
    holdings: dict[int, tuple[Series, float]],
    cost_model: RegisteredAccountCostModel,
    *,
    fx: Series | None,
    notional_cad: float = 100_000.0,
) -> float:
    if previous is None:
        return 0.0
    previous_weights = {int(iid): float(w) for iid, w in previous.weights.items()}
    cost = 0.0
    for iid in set(previous_weights) | set(holdings):
        delta = holdings.get(iid, (None, 0.0))[1] - previous_weights.get(iid, 0.0)  # type: ignore[index]
        if not delta:
            continue
        series = holdings.get(iid, (None, 0.0))[0]
        if series is None or not series.closes:
            # A full exit still pays the variable component; omit only the unknown commission.
            cost += (
                abs(delta)
                * notional_cad
                * (cost_model.slippage_bps + cost_model.spread_bps + cost_model.churn_penalty_bps)
                / 10_000
            )
            continue
        price_cad = series.closes[0] * _fx_to_cad(series.currency, fx, series.dates[0])
        cost += cost_model.trade_cost(abs(delta) * notional_cad / price_cad, price_cad)
    return cost / notional_cad


def snapshot_outcomes(
    session: Session,
    *,
    horizon_months: int = 1,
    asof: date | None = None,
    cost_model: RegisteredAccountCostModel | None = None,
) -> list[SnapshotOutcome]:
    """Realized outcome of every snapshot mature at ``asof``, oldest first.

    Only strictly post-snapshot daily bars enter a return. A snapshot whose holdings or
    benchmark cannot be priced over the horizon is left out rather than scored as zero.
    """
    if horizon_months < 1:
        raise ValueError("horizon_months must be at least 1")
    asof = asof or datetime.now(tz=UTC).date()
    cost_model = cost_model or RegisteredAccountCostModel()
    snapshots = list(session.scalars(select(StrategySnapshot).order_by(StrategySnapshot.ts)))
    snapshots = [row for row in snapshots if _add_months(row.ts.date(), horizon_months) <= asof]
    if not snapshots:
        return []
    earliest = min(row.ts for row in snapshots)
    fx = _load_series(session, "USDCAD", earliest, _midnight(asof))
    benchmark = _load_series(session, "XEQT", earliest, _midnight(asof))
    if benchmark is None:
        raise ValueError("XEQT daily bars are required for snapshot reporting")

    outcomes: list[SnapshotOutcome] = []
    previous_by_strategy: dict[str, StrategySnapshot] = {}
    for snapshot in snapshots:
        horizon_end = _add_months(snapshot.ts.date(), horizon_months)
        previous = previous_by_strategy.get(snapshot.strategy)
        previous_by_strategy[snapshot.strategy] = snapshot
        if horizon_end > asof:
            continue
        outcome = _snapshot_return(session, snapshot, horizon_end, fx=fx)
        benchmark_return = _return_over_horizon(benchmark, fx, snapshot.ts.date(), horizon_end)
        if outcome is None or benchmark_return is None:
            continue
        portfolio_return, holdings = outcome
        outcomes.append(
            SnapshotOutcome(
                strategy=snapshot.strategy,
                asof=snapshot.ts.date(),
                horizon_end=horizon_end,
                portfolio_return=portfolio_return,
                cost_return=_turnover_cost_return(snapshot, previous, holdings, cost_model, fx=fx),
                benchmark_return=benchmark_return,
            )
        )
    return outcomes


def build_snapshot_report(
    session: Session,
    *,
    horizon_months: int = 1,
    asof: date | None = None,
    cost_model: RegisteredAccountCostModel | None = None,
) -> list[SnapshotReportRow]:
    """Score mature snapshots against XEQT using strictly post-snapshot daily bars."""
    excess_by_strategy: dict[str, list[float]] = {}
    for outcome in snapshot_outcomes(
        session, horizon_months=horizon_months, asof=asof, cost_model=cost_model
    ):
        excess_by_strategy.setdefault(outcome.strategy, []).append(outcome.excess)
    return [
        SnapshotReportRow(
            strategy=strategy,
            horizon_months=horizon_months,
            mean_excess=sum(values) / len(values),
            hit_rate=sum(value > 0 for value in values) / len(values),
            n_snapshots=len(values),
        )
        for strategy, values in sorted(excess_by_strategy.items())
    ]

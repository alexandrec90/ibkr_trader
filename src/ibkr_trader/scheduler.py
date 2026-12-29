"""APScheduler wiring for `serve`: periodic ingestion polls + disk maintenance.

No trading here — the paper loop stays out until backtests justify it (see TODO §4). Each job
is wrapped by ``_guard`` so a single failure logs and the scheduler keeps running rather than
dying. Cadence and rate-limit spacing come from ``Settings`` (all off unless `serve` runs).

Two things ``_guard`` does beyond swallowing the exception, both learned from a six-day silent
outage (the database was stopped; every run logged "executed successfully" anyway):

- **it records the outcome** to ``job_health``, which persists a parseable artifact that
  `ibkr-trader health` reads. Swallowing a failure is right; hiding it is not.
- **it retries a job that failed on a dead database**, instead of leaving a daily job to wait
  a full day. Only connection-shaped errors are retried — a missing credential will not fix
  itself in five minutes, so retrying it would just be noise.
"""

import json
import logging
import os
import threading
import time
import zlib
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from ibkr_trader import job_health
from ibkr_trader.config import Settings, get_settings
from ibkr_trader.db.models import Instrument, PriceBar
from ibkr_trader.db.session import get_session
from ibkr_trader.maintenance import prune_scored_raw

logger = logging.getLogger(__name__)

#: Failures worth retrying sooner than the next scheduled run: the database was unreachable or
#: the connection dropped. Anything else (bad credentials, a provider rejecting the request) is
#: recorded and left to its normal cadence.
TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (OperationalError, InterfaceError, DBAPIError)

#: Backoff for those retries. Deliberately short-then-long: a container that started before its
#: database usually recovers within seconds, and a longer outage should not spin.
RETRY_DELAYS_SECONDS: tuple[int, ...] = (300, 900, 3600)

#: How long after start a job that came back overdue waits before its catch-up run. A restart
#: no longer resets a job's cadence (``job_health.next_due``), so a long outage leaves several
#: overdue at once; this keeps the heavy ones (archiving an undrained backlog) out of the
#: process's first seconds. ``start_now`` jobs are exempt by definition.
CATCH_UP_DELAY_SECONDS = 300

#: The least gap between two jobs' first runs (see ``_stagger``). The startup jobs used to all
#: fire in the same second; after every Docker VM boot on 2026-10-09 that burst took `serve`
#: to 1.65 GiB within minutes, and with nothing capping it, ran the 4 GB VM out of memory.
STARTUP_STAGGER_SECONDS = 180

#: The wall clock a daily ``at=`` job keeps: the US (and TSX) session closes at 16:00 here.
#: `prices` used to run every 24 h from whenever `serve` started, which on 2026-10-08 and
#: 2026-10-12 was mid-session — each day's newest bar was an unfinished snapshot.
DAILY_JOB_TIMEZONE = ZoneInfo("America/New_York")

#: How often `serve` asks whether this month's forward snapshot is still owed. Asking is one
#: count query; the snapshot itself (about 2.5 minutes and 400 MB, measured 2026-11-07) runs
#: once, on the first check of a month that finds fresh bars. A failed one retries at the
#: next check rather than waiting a month.
FORWARD_SNAPSHOT_CHECK_SECONDS = 6 * 3600

#: A daily job owed a run at startup leaves it to its slot when that is this close, so two runs
#: of one label never overlap (a full price refresh is throttled per symbol and runs long).
DAILY_CATCH_UP_MIN_LEAD = timedelta(hours=2)

_Item = TypeVar("_Item")


def _fail_if_every_item_failed(
    label: str, attempted: int, failures: int, last_error: BaseException | None
) -> None:
    """Re-raise when a per-item loop swallowed an error for *every* item.

    Skipping one bad ticker is the point of those loops; swallowing all 190 is not. While the
    database was down, ``poll_finnhub_news`` fetched every symbol from Finnhub fine, failed to
    write every single one, and reported "upserted 0 articles across 190 symbols" — a line that
    reads like a quiet news day and is indistinguishable from one. Raising here lets `_guard`
    record the real error and, for a connection failure, retry instead of waiting the cadence.

    The original exception is re-raised rather than wrapped, so its type still drives the
    transient-retry decision.
    """
    if attempted and failures == attempted and last_error is not None:
        logger.error("%s: all %d item(s) failed; failing the job", label, attempted)
        raise last_error


def _run_each(
    items: Sequence[_Item], run: Callable[[_Item], int], failed: str
) -> tuple[list[tuple[_Item, int]], list[BaseException]]:
    """Run ``run`` on every item, logging a failure as ``failed % item`` and moving on.

    The one place a per-item loop catches broadly, so each caller decides what a failure
    costs: ``_fail_if_every_item_failed`` for a symbol loop, the first error for the macro
    job. Returns each succeeding item with its count, and the errors in the order raised.
    """
    results: list[tuple[_Item, int]] = []
    errors: list[BaseException] = []
    for item in items:
        try:
            results.append((item, run(item)))
        except Exception as exc:
            logger.exception(failed, item)
            errors.append(exc)
    return results, errors


def _read_universe_file(path: str) -> list[str]:
    try:
        with open(path) as handle:
            return [line.strip().upper() for line in handle if line.strip()]
    except OSError:
        logger.warning("universe file %r not readable; finnhub-news poll is a no-op", path)
        return []


def poll_social() -> int:
    """Load Reddit and X posts from social-scraper's archive export into ``social_posts``.

    Replaced the PRAW poll, which needed a Reddit API key the owner cannot obtain.
    social-scraper collects the posts keylessly and exports them to the pooled archive;
    the connector reads them back through the configured archive backend, and raises when
    that archive holds no export at all rather than returning a 0 that reads as quiet.
    """
    from data_lake.ingestion.social.social_scraper import SocialScraperConnector

    count = SocialScraperConnector().fetch()
    logger.info("social poll upserted %d posts", count)
    return count


#: The social job's recorded result while no archive backend is configured: it lands in the
#: health table's result column, so the gap stays visible without failing the check every
#: 30 minutes.
SOCIAL_UNCONFIGURED = "skipped: archive_backend is 'none' (social posts load from the archive)"


def poll_social_job(settings: Settings | None = None) -> int | str:
    """Poll social posts, or skip while no archive backend is configured, as the archive jobs
    do. With ``none`` the connector raises "no archive backend configured" on every poll and
    would hold `ibkr-trader health` red over a source nobody had set up yet.

    Defaults to `get_settings()`, the object `configure_lake` hands the connector, so the
    check reads the same backend the poll would use.
    """
    settings = settings or get_settings()
    if settings.archive_backend == "none":
        logger.info("social poll %s", SOCIAL_UNCONFIGURED)
        return SOCIAL_UNCONFIGURED
    return poll_social()


def poll_trends(keywords: list[str]) -> int:
    if not keywords:
        logger.info("trends poll skipped: no trends_keywords configured")
        return 0
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    count = GoogleTrendsConnector().fetch(keywords=keywords)
    logger.info("trends poll upserted %d points", count)
    return count


def poll_trends_pairs(
    pairs: list[tuple[str, str]],
    geo: str = "",
    timeframe: str = "today 5-y",
    refresh_after_days: float = 14.0,
) -> int:
    """Fetch interest for (symbol, search-term) pairs, ONE keyword per request.

    One keyword per request keeps every series on its own 0-100 scale — a multi-keyword
    payload is normalized against the batch max, which crushes low-volume terms into
    quantization noise. The connector's module throttle spaces requests ~60 s apart, so N
    keywords take ~N minutes; a failing keyword is logged and skipped. Default timeframe
    ``today 5-y`` returns ~5 years of weekly points, so the first run doubles as backfill.

    ``refresh_after_days`` skips keywords whose stored series is already fresh: weekly
    buckets mean a keyword fetched < 14 days ago can have nothing new (the newest complete
    week is always 7-13 days old), so reruns cost seconds and a partially-failed batch
    resumes from the failed keywords. Pass 0 to force a full re-fetch.
    """
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    connector = GoogleTrendsConnector()
    total = 0
    fetched = 0
    failures = 0
    last_error: BaseException | None = None
    for symbol, keyword in pairs:
        try:
            points = connector.fetch(
                keywords=[keyword],
                geo=geo,
                timeframe=timeframe,
                skip_if_newer_than_days=refresh_after_days,
            )
        except Exception as exc:
            failures += 1
            last_error = exc
            logger.exception("trends poll failed for %s (%r)", symbol, keyword)
        else:
            total += points
            fetched += 1 if points else 0
    logger.info(
        "trends poll upserted %d points across %d keywords (%d fetched, %d failed)",
        total,
        len(pairs),
        fetched,
        failures,
    )
    _fail_if_every_item_failed("trends poll", len(pairs), failures, last_error)
    return total


def poll_trends_mapping(mapping_file: str, geo: str = "", timeframe: str = "today 5-y") -> int:
    """Batch-poll Trends from a ``TICKER,search term`` mapping file (soft no-op if missing)."""
    from data_lake.ingestion.social.google_trends import read_mapping_file

    try:
        pairs = read_mapping_file(mapping_file)
    except OSError:
        logger.warning("trends mapping file %r not readable; trends poll is a no-op", mapping_file)
        return 0
    return poll_trends_pairs(pairs, geo=geo, timeframe=timeframe)


def poll_trends_job(settings: Settings) -> int:
    """The scheduled trends job: mapping file when present, else ad-hoc trends_keywords."""
    if settings.trends_mapping_file and Path(settings.trends_mapping_file).exists():
        return poll_trends_mapping(settings.trends_mapping_file)
    return poll_trends(settings.trends_keywords)


def poll_newsapi_pairs(
    pairs: list[tuple[str, str]],
    refresh_after_hours: float = 12.0,
    max_requests: int = 90,
) -> int:
    """Fetch NewsAPI headlines for (symbol, query) pairs, one request per pair.

    Free-tier protections, in order:
    - **freshness skip**: a symbol whose newsapi articles were fetched within
      ``refresh_after_hours`` is skipped without spending a request (free-tier articles are
      delayed 24 h, so re-polling sooner than ~12 h can't surface anything new);
    - **request budget**: at most ``max_requests`` requests per run (free tier is 100/day —
      the default leaves headroom for ad-hoc queries);
    - **fatal abort**: a 401/426/429 response means every remaining call would fail too
      (bad key / plan limit / quota exhausted), so the run stops instead of failing through
      the whole list. Other per-query failures are logged and skipped.
    """
    from datetime import UTC, datetime

    from data_lake.ingestion.news.newsapi import (
        FATAL_STATUSES,
        NewsApiConnector,
        NewsApiProviderError,
        fresh_tagged_symbols,
    )

    fresh: set[str] = set()
    if refresh_after_hours > 0:
        cutoff = datetime.now(UTC) - timedelta(hours=refresh_after_hours)
        fresh = fresh_tagged_symbols(cutoff)

    connector = NewsApiConnector()
    total = 0
    requests_used = 0
    skipped_fresh = 0
    for index, (symbol, query) in enumerate(pairs):
        if symbol in fresh:
            skipped_fresh += 1
            continue
        if requests_used >= max_requests:
            logger.warning(
                "newsapi poll stopped at the %d-request budget; %d pair(s) left for a later run",
                max_requests,
                len(pairs) - index,
            )
            break
        requests_used += 1
        try:
            total += connector.fetch(query=query, symbol=symbol)
        except NewsApiProviderError as exc:
            if exc.status_code in FATAL_STATUSES:
                logger.error(
                    "newsapi poll aborted at %s (%r): %s — remaining %d pair(s) would fail too",
                    symbol,
                    query,
                    exc,
                    len(pairs) - index - 1,
                )
                break
            logger.exception("newsapi poll failed for %s (%r)", symbol, query)
        except Exception:
            logger.exception("newsapi poll failed for %s (%r)", symbol, query)
    logger.info(
        "newsapi poll upserted %d articles across %d pairs (%d requests, %d fresh-skipped)",
        total,
        len(pairs),
        requests_used,
        skipped_fresh,
    )
    return total


def poll_newsapi_job(settings: Settings) -> int:
    """The scheduled NewsAPI job: batch the mapping file, or no-op when it is absent.

    ``poll_newsapi_pairs`` existed with full free-tier protection long before anything called
    it on a schedule — it was reachable only through `ingest news --mapping-file`, so NewsAPI
    was a manual source that nobody ran manually.
    """
    mapping_file = getattr(settings, "newsapi_mapping_file", "")
    if not mapping_file or not Path(mapping_file).exists():
        logger.info("newsapi poll skipped: mapping file %r not present", mapping_file)
        return 0
    from data_lake.ingestion.social.google_trends import read_mapping_file

    try:
        pairs = read_mapping_file(mapping_file)
    except (OSError, ValueError):
        logger.warning("newsapi mapping file %r not readable; poll is a no-op", mapping_file)
        return 0
    return poll_newsapi_pairs(
        pairs,
        refresh_after_hours=settings.newsapi_refresh_after_hours,
        max_requests=settings.newsapi_max_requests,
    )


def poll_finnhub_news(
    universe_file: str,
    request_spacing_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
    date_from: str = "",
    date_to: str = "",
) -> int:
    """Fetch company news for every universe symbol, spacing calls under the free-tier limit.

    A per-symbol failure is logged and skipped so one bad ticker doesn't abort the whole poll.
    Re-runs are cheap by construction: it is one API call per symbol regardless of window, and
    overlapping articles are idempotent upserts. ``date_from``/``date_to`` widen the window
    (default: connector's last-7-days) — pass ~1 year for the initial backfill.
    """
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    symbols = _read_universe_file(universe_file)
    connector = FinnhubNewsConnector()
    total = 0
    failures = 0
    last_error: BaseException | None = None
    for index, symbol in enumerate(symbols):
        if index:
            sleep(request_spacing_seconds)
        try:
            total += connector.fetch(symbol=symbol, date_from=date_from, date_to=date_to)
        except Exception as exc:
            failures += 1
            last_error = exc
            logger.exception("finnhub-news poll failed for %s", symbol)
    logger.info(
        "finnhub-news poll upserted %d articles across %d symbols (%d failed)",
        total,
        len(symbols),
        failures,
    )
    _fail_if_every_item_failed("finnhub-news poll", len(symbols), failures, last_error)
    return total


def backfill_finnhub_news(
    universe_file: str,
    *,
    backfill_days: int,
    chunk_days: int,
    max_requests: int,
    request_spacing_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Walk each universe symbol's Finnhub news history back to the rolling free-tier floor.

    Thin wrapper over ``finnhub_backfill.run_backfill`` (which owns the cursor/split/budget
    logic); missing universe file is a soft no-op like the regular poll.
    """
    from data_lake.ingestion.news.finnhub_backfill import run_backfill

    symbols = _read_universe_file(universe_file)
    if not symbols:
        return 0
    count = run_backfill(
        symbols,
        backfill_days=backfill_days,
        chunk_days=chunk_days,
        max_requests=max_requests,
        request_spacing_seconds=request_spacing_seconds,
        sleep=sleep,
    )
    logger.info("finnhub backfill upserted %d articles across %d symbols", count, len(symbols))
    return count


def poll_yahoo_prices() -> int:
    """Incremental Yahoo daily-bar refresh for every instrument Yahoo already tracks.

    The connector fetches from the newest stored day onward — that day included, so a bar
    stored mid-session is replaced by the settled one — and throttles itself, so a machine
    that was off for days simply catches up on the next run. Every symbol costs one request
    per run, current or not. A failing symbol is logged and skipped.
    """
    from data_lake.ingestion.market.yahoo import YahooConnector
    from data_lake.ingestion.market.yahoo_common import tracked_yahoo_symbols

    with get_session() as session:
        symbols = tracked_yahoo_symbols(session)
    connector = YahooConnector()
    results, errors = _run_each(
        symbols, lambda symbol: connector.fetch(symbol=symbol), "price poll failed for %s"
    )
    total = sum(count for _, count in results)
    logger.info(
        "price poll upserted %d bars across %d symbols (%d failed)",
        total,
        len(symbols),
        len(errors),
    )
    _fail_if_every_item_failed(
        "price poll", len(symbols), len(errors), errors[-1] if errors else None
    )
    return total


#: Overlap fetched before the newest stored FX bar — re-upserts are idempotent, and the small
#: overlap heals late corrections around the boundary day.
_FX_REFRESH_OVERLAP_DAYS = 3

#: How far back :func:`_newest_fx_bar` looks before it scans the pair's whole history. An
#: unbounded ``max(ts)`` plans over every ``price_bars`` chunk and leaves ~63 MB of catalog
#: cache in its backend (see ``PLAN_CACHE_OPTION`` in db/session.py, which keeps this bound
#: a plan-time constant). A pair polled on schedule always has a bar inside it.
_FX_NEWEST_LOOKBACK = timedelta(days=45)


def _newest_fx_bar(session: Session, pair: str, *, now: datetime | None = None) -> datetime | None:
    """The newest stored bar of ``pair`` from any source, looking in the recent window first."""
    query = (
        select(func.max(PriceBar.ts))
        .join(Instrument, Instrument.id == PriceBar.instrument_id)
        .where(Instrument.symbol == pair)
    )
    cutoff = (now or datetime.now(UTC)) - _FX_NEWEST_LOOKBACK
    recent = session.scalar(query.where(PriceBar.ts >= cutoff))
    return recent if recent is not None else session.scalar(query)


def poll_fx(pairs: list[str]) -> int:
    """Refresh daily FX bars from the newest stored bar forward (full history when empty).

    Both providers are refreshed per pair: FMP (the original series) and Yahoo (the deep
    ~2003+ backfill, see yahoo_fx.py). The backtest loader picks exactly one source per
    window by widest coverage, so keeping both current stops a long window from ever
    preferring a stale-but-longer series. Each provider fails independently.
    """

    from data_lake.ingestion.market.fmp_fx import FmpFxConnector
    from data_lake.ingestion.market.yahoo_fx import YahooFxConnector

    fmp_connector = FmpFxConnector()
    yahoo_connector = YahooFxConnector()
    total = 0
    for pair in pairs:
        with get_session() as session:
            newest = _newest_fx_bar(session, pair.strip().upper())
        date_from = (
            (newest.date() - timedelta(days=_FX_REFRESH_OVERLAP_DAYS)).isoformat() if newest else ""
        )
        try:
            total += fmp_connector.fetch(pair=pair, date_from=date_from)
        except Exception:
            logger.exception("fmp fx poll failed for %s", pair)
        try:
            # incremental from the newest yahoo-source bar; when the yahoo series doesn't
            # exist yet this is the full-history deep backfill (one request, self-healing)
            total += yahoo_connector.fetch(pair=pair)
        except Exception:
            logger.exception("yahoo fx poll failed for %s", pair)
    logger.info("fx poll upserted %d bars across %d pairs", total, len(pairs))
    return total


def poll_prices_job(settings: Settings) -> int:
    """The scheduled market-data job: Yahoo equity/ETF bars, then FX pairs."""
    return poll_yahoo_prices() + poll_fx(settings.fx_pairs)


def poll_index_membership() -> int:
    """Refresh the point-in-time S&P 500 membership spans — one small free download.

    The source (fja05680/sp500, MIT) is updated every couple of months; a daily check is
    cheap and keeps a removal from lingering. The connector refuses a download that would
    wipe the table, so a broken file fails the job loudly instead of emptying the universe.
    """
    from data_lake.ingestion.market.index_membership import Sp500MembershipConnector

    count = Sp500MembershipConnector().fetch()
    logger.info("index membership: %d S&P 500 spans upserted", count)
    return count


def poll_listings(settings: Settings) -> dict[str, int]:
    """Start tracking liquid TSX and US stocks the database does not have yet.

    At most ``listings_max_new`` a run, most traded first: each is one throttled Yahoo
    request, and the first run finds well over a thousand. See ``ibkr_trader.listings``.
    """
    from ibkr_trader import listings

    found = listings.find_new(min_traded_cad=settings.listings_min_traded_cad)
    todo = found[: settings.listings_max_new]
    today = datetime.now(UTC).date()
    results, errors = _run_each(
        todo, lambda listing: listings.track(listing, today), "could not start tracking %s"
    )
    _fail_if_every_item_failed(
        "listings poll", len(todo), len(errors), errors[-1] if errors else None
    )
    summary = {
        "added": len(results),
        "added_tsx": sum(listing.symbol.endswith(".TO") for listing, _ in results),
        "failed": len(errors),
        "left": len(found) - len(todo),
    }
    logger.info("listings: %s", summary)
    return summary


def poll_ipo_calendar() -> int:
    """Upsert Finnhub's IPO calendar (a week back to 90 days out) -- one request."""
    from data_lake.ingestion.market.finnhub_ipo import FinnhubIpoCalendarConnector

    count = FinnhubIpoCalendarConnector().fetch()
    logger.info("ipo calendar: %d deals upserted", count)
    return count


def poll_ipo_filings() -> int:
    """Upsert EDGAR registration filings (S-1/F-1/DRS, amendments, 424B4, RW) since last run.

    The connector resumes a few days before its newest row on its own and fails on an empty
    SEC_USER_AGENT, so a missing setting shows red in `health` rather than as a quiet zero.
    """
    from data_lake.ingestion.market.sec_edgar import EdgarRegistrationConnector

    count = EdgarRegistrationConnector().fetch()
    logger.info("ipo filings: %d EDGAR filings upserted", count)
    return count


def rotation_slice(symbols: Sequence[str], rotation_days: int, today: date) -> list[str]:
    """The symbols due on ``today`` when every symbol is refreshed once per ``rotation_days``.

    A symbol's day is a stable hash of its name (CRC-32, not ``hash()``, which is salted per
    process), so the slice is the same across restarts and machines and a newly tracked symbol
    simply joins one day's slice. ``rotation_days`` of 1 or less means every symbol, every day.
    """
    if rotation_days <= 1:
        return list(symbols)
    slot = today.toordinal() % rotation_days
    return [s for s in symbols if zlib.crc32(s.encode("utf-8")) % rotation_days == slot]


#: Which of the day's fundamentals slice have already landed, beside the health artifact (in
#: the container, the ``applogs`` volume, which outlives a recreate).
FUNDAMENTALS_PROGRESS_FILE = "fundamentals-progress.json"


def _fundamentals_progress_path(settings: Settings) -> Path | None:
    """The progress file, or ``None`` when the health artifact is disabled (so is this)."""
    health = getattr(settings, "scheduler_health_file", "")
    return Path(health).with_name(FUNDAMENTALS_PROGRESS_FILE) if health else None


def _load_slice_progress(path: Path | None, day: date) -> set[str]:
    """The symbols already done in ``day``'s slice; empty for another day's or a bad file."""
    if path is None:
        return set()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(loaded, dict) or loaded.get("day") != day.isoformat():
        return set()
    done = loaded.get("done")
    return {str(s) for s in done} if isinstance(done, list) else set()


def _save_slice_progress(path: Path | None, day: date, done: set[str]) -> None:
    """Record ``done`` for ``day``. Never raises: losing it costs a re-fetch, not the run."""
    if path is None:
        return
    payload = json.dumps({"day": day.isoformat(), "done": sorted(done)})
    temp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(payload, encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        logger.warning("could not record fundamentals progress to %s", path, exc_info=True)


def poll_fundamentals(settings: Settings, today: date | None = None) -> int:
    """Refresh today's slice of tracked symbols' Yahoo corporate data.

    One symbol is ~11 throttled Yahoo requests (statements, earnings dates with EPS estimate
    and actual, dividends, splits, the announced next ex-dividend date, share counts), so the
    tracked universe is spread over ``fundamentals_rotation_days`` (see ``rotation_slice``).
    Upcoming earnings dates are also caught daily by the market-wide Finnhub calendar, so a
    slice whose day was missed costs freshness, not coverage.

    A slice is still hours of calls (319 symbols on 2026-11-11), longer than `serve`
    reliably lives between redeploys and engine restarts. So each symbol that lands is
    recorded (``FUNDAMENTALS_PROGRESS_FILE``) and a run fetches only the rest of the day's
    slice, and no more than ``fundamentals_batch_symbols`` of it: the job runs every
    ``poll_fundamentals_hours`` and each run is short enough to finish between restarts.
    Running the whole slice in one go, a run recorded nothing until its last symbol, so a day
    with restarts closer together than the slice took recorded no run at all: `health` read
    `fundamentals` stale from 2026-11-07 to 2026-12-02, while on that last morning 233 of
    the day's 319 symbols had landed with no run recorded. Once
    the day's slice is done, a run fetches nothing and returns 0.
    """
    from data_lake.ingestion.market.yahoo_common import tracked_yahoo_symbols
    from data_lake.ingestion.market.yahoo_fundamentals import YahooFundamentalsConnector

    with get_session() as session:
        symbols = tracked_yahoo_symbols(session)
    day = today or datetime.now(UTC).date()
    due = rotation_slice(symbols, settings.fundamentals_rotation_days, day)
    progress = _fundamentals_progress_path(settings)
    done = _load_slice_progress(progress, day) & set(due)
    remaining = [symbol for symbol in due if symbol not in done]
    todo = remaining[: max(1, settings.fundamentals_batch_symbols)]
    connector = YahooFundamentalsConnector()

    def fetch(symbol: str) -> int:
        count = connector.fetch(symbol=symbol)
        done.add(symbol)
        _save_slice_progress(progress, day, done)
        return count

    results, errors = _run_each(todo, fetch, "fundamentals poll failed for %s")
    total = sum(count for _, count in results)
    logger.info(
        "fundamentals poll upserted %d rows across %d of today's %d symbols "
        "(%d done earlier today, %d left for later runs, %d failed)",
        total,
        len(todo),
        len(due),
        len(due) - len(remaining),
        len(remaining) - len(todo),
        len(errors),
    )
    _fail_if_every_item_failed(
        "fundamentals poll", len(todo), len(errors), errors[-1] if errors else None
    )
    return total


def poll_earnings_calendar(settings: Settings) -> int:
    """Upsert Finnhub's market-wide earnings calendar for instruments we already track."""
    from data_lake.ingestion.market.finnhub_earnings import FinnhubEarningsCalendarConnector

    count = FinnhubEarningsCalendarConnector().fetch(
        days_ahead=settings.earnings_calendar_days_ahead
    )
    logger.info("earnings calendar: %d events upserted", count)
    return count


def _macro_parts(settings: Settings) -> list[tuple[str, Callable[[], int]]]:
    """The macro job's independent sources, as (label, run) pairs."""
    from data_lake.ingestion.macro.bank_of_canada import (
        BankOfCanadaRateConnector,
        BankOfCanadaScheduleConnector,
    )
    from data_lake.ingestion.macro.fomc import FomcCalendarConnector
    from data_lake.ingestion.macro.fred import FredReleaseCalendarConnector, FredSeriesConnector

    return [
        ("fred_series", lambda: FredSeriesConnector().fetch(series_ids=settings.fred_series)),
        (
            "fred_releases",
            lambda: FredReleaseCalendarConnector().fetch(release_ids=settings.fred_release_ids),
        ),
        ("fomc", lambda: FomcCalendarConnector().fetch()),
        ("boc_rate", lambda: BankOfCanadaRateConnector().fetch()),
        ("boc_schedule", lambda: BankOfCanadaScheduleConnector().fetch()),
    ]


def run_macro(
    settings: Settings, parts: Sequence[tuple[str, Callable[[], int]]] | None = None
) -> dict[str, int]:
    """Rates and the macro calendar: FRED series + release dates, FOMC, Bank of Canada.

    Every source runs even when another fails -- a missing FRED key must not stop the keyless
    FOMC and Bank of Canada loads -- but any failure then fails the job, re-raising the first
    error so `health` shows it and a dead database still earns `_guard`'s retry.
    """
    runs = dict(parts if parts is not None else _macro_parts(settings))
    results, errors = _run_each(list(runs), lambda label: runs[label](), "macro poll: %s failed")
    summary = dict(results)
    logger.info("macro poll: %s", summary)
    if errors:
        raise errors[0]
    return summary


def poll_buybacks() -> int:
    """Upsert SEC XBRL repurchase facts for every tracked symbol (non-SEC filers are skipped)."""
    from data_lake.ingestion.market.sec_xbrl import SecFactsConnector
    from data_lake.ingestion.market.yahoo_common import tracked_yahoo_symbols

    with get_session() as session:
        symbols = tracked_yahoo_symbols(session)
    count = SecFactsConnector().fetch(symbols=symbols)
    logger.info("buybacks: %d SEC facts upserted across %d symbols", count, len(symbols))
    return count


#: Tiingo's public ticker list (~800 KB) changes slowly: cached beside the usage ledger and
#: re-downloaded weekly rather than on every hourly pricing run.
_TIINGO_LISTINGS_MAX_AGE = timedelta(days=7)


def _tiingo_listings(cache_path: Path, *, now: datetime | None = None) -> dict:
    """Tiingo's supported-ticker listings, from a weekly-refreshed local cache of the zip.

    The index and IPO pricing jobs share the cache and fire on the same hourly beat, so a
    refresh lands by atomic replace: a reader sees the old zip or the new one, never half.
    """
    from data_lake.ingestion.market.tiingo import fetch_supported_tickers, parse_supported_tickers

    now = now or datetime.now(UTC)
    fresh = cache_path.exists() and (
        now - datetime.fromtimestamp(cache_path.stat().st_mtime, UTC) < _TIINGO_LISTINGS_MAX_AGE
    )
    if not fresh:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        partial = cache_path.with_name(f"{cache_path.name}.{threading.get_ident()}.part")
        partial.write_bytes(fetch_supported_tickers())
        partial.replace(cache_path)
    return parse_supported_tickers(cache_path.read_bytes())


def poll_index_prices(settings: Settings) -> dict[str, int]:
    """Price the S&P 500 membership spans that are not priced yet, within free budgets.

    Each run probes Yahoo for at most ``index_prices_max_yahoo`` spans (current members and
    removed-but-still-trading ones) and, with a ``TIINGO_API_KEY``, prices dead members from
    Tiingo inside its free-tier ledger. Once everything is resolved a run costs one query, so
    the hourly cadence is the backfill's speed, not a standing cost. Members priced from Yahoo
    then stay current through the ordinary ``prices`` poll; dead ones never change.
    """
    from data_lake.ingestion.market.index_pricing import resolve_index_prices
    from data_lake.ingestion.market.tiingo import TiingoConnector, TiingoUsage

    tiingo = listings = None
    if settings.tiingo_api_key:
        usage_path = Path(settings.tiingo_usage_file)
        tiingo = TiingoConnector(usage=TiingoUsage(usage_path))
        listings = _tiingo_listings(usage_path.with_name("tiingo-supported-tickers.zip"))
    report = resolve_index_prices(
        since=date.fromisoformat(settings.index_universe_since),
        max_yahoo=settings.index_prices_max_yahoo,
        tiingo=tiingo,
        tiingo_listings=listings,
    )
    summary = {
        "already": report.already,
        "yahoo": report.resolved_yahoo,
        "tiingo": report.resolved_tiingo,
        "unpriced": report.unpriced,
        "deferred": report.deferred,
        "failed": len(report.failed),
    }
    logger.info("index prices: %s", summary)
    return summary


def poll_ipo_prices(settings: Settings) -> dict[str, int]:
    """Price the IPO cohort's listings that are not priced yet, then date every instrument.

    The cohort is Finnhub's priced deals since ``ipo_universe_since`` (seed their history
    once with ``ingest ipo --calendar-from``): live ones from Yahoo, at most
    ``ipo_prices_max_yahoo`` probes a run, dead ones from Tiingo inside the free-tier ledger
    it shares with ``poll_index_prices`` (the ledger file-locks itself, so the two jobs, or a
    CLI run beside `serve`, add to each other's counts). Tiingo's public ticker list is passed
    even without a key: it tells a dead listing from a live one, so dead ones never spend
    Yahoo's budget. ``listed_on`` is filled afterwards, from the IPO dates just priced.
    """
    from data_lake.ingestion.market.ipo_pricing import resolve_ipo_prices
    from data_lake.ingestion.market.listing_dates import resolve_listing_dates
    from data_lake.ingestion.market.tiingo import TiingoConnector, TiingoUsage

    usage_path = Path(settings.tiingo_usage_file)
    listings = _tiingo_listings(usage_path.with_name("tiingo-supported-tickers.zip"))
    tiingo = TiingoConnector(usage=TiingoUsage(usage_path)) if settings.tiingo_api_key else None
    report = resolve_ipo_prices(
        since=date.fromisoformat(settings.ipo_universe_since),
        max_yahoo=settings.ipo_prices_max_yahoo,
        tiingo=tiingo,
        tiingo_listings=listings,
    )
    dated = resolve_listing_dates(tiingo_listings=listings)
    summary = {
        "already": report.already,
        "yahoo": report.resolved_yahoo,
        "tiingo": report.resolved_tiingo,
        "unpriced": report.unpriced,
        "excluded": sum(report.excluded.values()),
        "deferred": report.deferred,
        "failed": len(report.failed),
        "listed_from_ipo": dated.from_ipo,
        "listed_from_tiingo": dated.from_tiingo,
        "listed_from_first_bar": dated.from_first_bar,
    }
    logger.info("ipo prices: %s", summary)
    return summary


def run_sentiment_scoring() -> dict[str, int]:
    from ibkr_trader.signals.sentiment import score_pending

    with get_session() as session:
        counts = score_pending(session)
    logger.info("sentiment scoring filled: %s", counts)
    return counts


def run_prune(min_age_days: int) -> dict[str, int]:
    with get_session() as session:
        counts = prune_scored_raw(session, min_age_days=min_age_days)
    logger.info("prune dropped raw payloads: %s", counts)
    return counts


def _archive_store(backend: str, label: str):
    """The configured object store, or ``None`` when archiving is switched off.

    The archive jobs are registered unconditionally, so a disabled backend has to be a clean
    no-op here rather than a failure — same shape as the newsapi/trends polls skipping on a
    missing mapping file. Registering them conditionally would be worse than it looks: the
    health registry is seeded from the previous run's artifact, so a job that stops being
    registered keeps its recorded ``interval_seconds`` and is reported ``stale`` forever.
    """
    if backend == "none":
        logger.info("%s skipped: archive_backend is 'none'", label)
        return None
    from data_lake.archive import store_from_settings

    return store_from_settings()


def run_archive_bars(settings: Settings) -> dict[str, int]:
    """Offload intraday bars past the hot window to object storage, then delete them locally.

    This is the job that bounds local disk. Daily bars are never touched — ``archive_price_bars``
    refuses them outright — so the trainer and backtester keep reading Postgres unchanged.
    """
    store = _archive_store(settings.archive_backend, "archive bars")
    if store is None:
        return {}
    from data_lake.archive import archive_price_bars

    with get_session() as session:
        result = archive_price_bars(
            session, store, older_than_days=settings.archive_bars_older_than_days
        )
    logger.info(
        "archived %d bars into %d partition(s), deleted %d local rows",
        result.rows_archived,
        len(result.objects),
        result.rows_removed,
    )
    return {"bars_archived": result.rows_archived}


def run_archive_raw(settings: Settings) -> dict[str, int]:
    """Offload scored raw provider payloads, then NULL the local blobs.

    Non-destructive, unlike ``run_prune``: the row (title, body, sentiment, hashed author)
    stays in Postgres and ``archive restore-raw`` can bring the payload back for reprocessing.
    Note that NULLing does not shrink the database file — see the VACUUM note in
    docs/operations/remote-archive.md.
    """
    store = _archive_store(settings.archive_backend, "archive raw")
    if store is None:
        return {}
    from data_lake.archive import archive_raw_payloads

    with get_session() as session:
        result = archive_raw_payloads(
            session, store, min_age_days=settings.archive_raw_min_age_days
        )
    logger.info(
        "archived %d payloads into %d partition(s), NULLed %d local blobs",
        result.rows_archived,
        len(result.objects),
        result.rows_removed,
    )
    return {"payloads_archived": result.rows_archived}


#: The gateway job's recorded result when the watch is switched off, so `health` shows why it
#: never probes instead of failing every five minutes against a gateway nobody started.
GATEWAY_WATCH_OFF = "skipped: GATEWAY_WATCH_ENABLED is false"

#: The major-IPO alert's cadence. Fixed, not a setting: it reads only the database, so hourly
#: costs nothing and bounds how long a new filing waits behind its poll.
IPO_ALERT_INTERVAL_SECONDS = 3600


def gateway_watch_job(settings: Settings) -> Callable[[], object]:
    """The ``gateway`` job: a stateful ``GatewayWatch``, or a no-op while switched off.

    Registered unconditionally, like the archive jobs, so switching it off never leaves a
    seeded health entry reading stale forever.
    """
    if not settings.gateway_watch_enabled:
        return lambda: GATEWAY_WATCH_OFF
    from ibkr_trader.gateway_watch import watch_from_settings

    return watch_from_settings(settings)


def _schedule_retry(
    scheduler: BlockingScheduler | None,
    wrapped: Callable[[], None],
    label: str,
    attempt: int,
    retry_delays: Sequence[int],
) -> bool:
    """Queue a one-shot retry after a transient failure. Returns whether one was scheduled.

    Without this, a job that fires at startup (prices, the Finnhub backfill) and finds the
    database still coming up burns its only run and waits a full 24 h — which is exactly how a
    restart during a database outage cost a day of bars.
    """
    if scheduler is None or not retry_delays:
        return False
    if attempt > len(retry_delays):
        logger.error(
            "job %r has failed %d times in a row; leaving it to its next scheduled run",
            label,
            attempt,
        )
        return False
    delay = retry_delays[attempt - 1]
    try:
        scheduler.add_job(
            wrapped,
            "date",
            run_date=datetime.now(UTC) + timedelta(seconds=delay),
            id=f"{label}_retry",
            replace_existing=True,
        )
    except Exception:  # a scheduler that is shutting down, say — never fail the job for this
        logger.exception("could not schedule a retry for %r", label)
        return False
    logger.warning("job %r failed transiently; retrying in %ds (attempt %d)", label, delay, attempt)
    return True


def _guard(
    job: Callable[[], object],
    label: str,
    *,
    scheduler: BlockingScheduler | None = None,
    retry_delays: Sequence[int] = RETRY_DELAYS_SECONDS,
    artifact_path: str = job_health.DEFAULT_ARTIFACT,
) -> Callable[[], None]:
    """Wrap a job so an exception is logged and recorded, not propagated.

    Keeping the scheduler alive is the point, but a swallowed failure that leaves no trace is
    how ingestion died quietly for six days. Every outcome lands in ``job_health`` and is
    flushed to the health artifact; transient (database-connection) failures also earn a retry.
    """

    def wrapped() -> None:
        try:
            result = job()
        except Exception as exc:
            logger.exception("scheduled job %r failed", label)
            attempt = job_health.record_failure(label, exc)
            if isinstance(exc, TRANSIENT_ERRORS):
                _schedule_retry(scheduler, wrapped, label, attempt, retry_delays)
        else:
            job_health.record_success(label, result)
        job_health.write_artifact(artifact_path)

    return wrapped


def wait_for_database(
    timeout_seconds: float = 120.0,
    *,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> bool:
    """Block until the database answers ``SELECT 1``, or the timeout expires. Never raises.

    Compose's ``depends_on: service_healthy`` only orders a ``compose up``; when the daemon
    restarts containers after a reboot the app can come back before its database. The jobs that
    fire at startup would then fail instantly, so this gives them something to start against.
    A ``False`` return is not fatal — jobs retry — but it is worth one loud log line.
    """
    deadline = now() + timeout_seconds
    delay = 1.0
    attempts = 0
    while True:
        attempts += 1
        try:
            with get_session() as session:
                session.execute(text("SELECT 1"))
        except Exception as exc:
            remaining = deadline - now()
            if remaining <= 0:
                logger.error(
                    "database still unreachable after %.0fs (%d attempts): %s",
                    timeout_seconds,
                    attempts,
                    exc,
                )
                return False
            logger.warning(
                "database not ready (attempt %d): %s; retrying in %.0fs", attempts, exc, delay
            )
            sleep(min(delay, remaining))
            delay = min(delay * 2, 15.0)
        else:
            if attempts > 1:
                logger.info("database reachable after %d attempt(s)", attempts)
            return True


def _register_market_data_jobs(register: Callable[..., None], settings: Settings) -> None:
    """Daily bars, plus the point-in-time S&P 500 universe, through ``register``.

    ``prices`` runs daily after the close (``poll_prices_at``, New York time) and on startup
    only when a slot passed without a success: bars go stale whenever the machine was off,
    but a routine restart mid-session would only store an unfinished day. ``index_membership``
    fires on startup, since ``index_prices`` has nothing to price until membership spans exist.
    """
    register(
        "prices_poll",
        "prices",
        lambda: poll_prices_job(settings),
        seconds=24 * 3600,
        start_now=True,
        at=settings.poll_prices_at,
    )
    register(
        "index_membership_poll",
        "index_membership",
        poll_index_membership,
        seconds=settings.poll_index_membership_hours * 3600,
        start_now=True,
    )
    register(
        "index_prices_poll",
        "index_prices",
        lambda: poll_index_prices(settings),
        seconds=settings.poll_index_prices_minutes * 60,
    )
    register(
        "listings_poll",
        "listings",
        lambda: poll_listings(settings),
        seconds=settings.poll_listings_hours * 3600,
        start_now=True,  # a run picks up where the last one stopped, so an extra one helps
    )


def _register_archive_jobs(register: Callable[..., None], settings: Settings) -> None:
    """Cold-storage offload, through `build_scheduler`'s ``register``.

    Deliberately *not* start_now: a run against an undrained backlog is long, which is not
    something to fire while the process is also coming up. ``archive_raw_payloads`` drains it
    in committed batches (data-lake ``archive/raw.py``), so its memory is one batch deep and
    a run cut short resumes where it stopped; reading the whole backlog at once took
    ``serve`` past its memory cap within seconds once 8.1 M social posts were eligible.
    """
    register(
        "archive_bars",
        "archive_bars",
        lambda: run_archive_bars(settings),
        seconds=settings.archive_bars_hours * 3600,
    )
    register(
        "archive_raw",
        "archive_raw",
        lambda: run_archive_raw(settings),
        seconds=settings.archive_raw_hours * 3600,
    )


def _register_text_jobs(register: Callable[..., None], settings: Settings) -> None:
    """The text pipeline -- social and news polls, raw pruning, the Finnhub backfill and
    sentiment scoring -- through `build_scheduler`'s ``register``, in that order."""
    register("social_poll", "social", poll_social_job, seconds=settings.poll_social_minutes * 60)
    register(
        "finnhub_news_poll",
        "finnhub_news",
        lambda: poll_finnhub_news(
            settings.news_universe_file, settings.finnhub_request_spacing_seconds
        ),
        seconds=settings.poll_finnhub_news_hours * 3600,
    )
    register(
        "newsapi_poll",
        "newsapi",
        lambda: poll_newsapi_job(settings),
        seconds=settings.poll_newsapi_hours * 3600,
    )
    register(
        "trends_poll",
        "trends",
        lambda: poll_trends_job(settings),
        seconds=settings.poll_trends_hours * 3600,
    )
    register(
        "prune_raw",
        "prune",
        lambda: run_prune(settings.prune_raw_min_age_days),
        seconds=settings.prune_raw_hours * 3600,
    )
    _register_finnhub_backfill(register, settings)
    register(
        "sentiment_score",
        "sentiment",
        run_sentiment_scoring,
        seconds=settings.score_sentiment_minutes * 60,
    )


def _register_finnhub_backfill(register: Callable[..., None], settings: Settings) -> None:
    """The Finnhub history backfill, through `build_scheduler`'s ``register``.

    A job first fires one interval after its last run; the backfill also fires on startup
    (free-tier history rolls off daily, and a completed backfill makes this near-free).
    """
    register(
        "finnhub_backfill",
        "finnhub_backfill",
        lambda: backfill_finnhub_news(
            settings.news_universe_file,
            backfill_days=settings.finnhub_backfill_days,
            chunk_days=settings.finnhub_backfill_chunk_days,
            max_requests=settings.finnhub_backfill_max_requests,
            request_spacing_seconds=settings.finnhub_request_spacing_seconds,
        ),
        seconds=settings.finnhub_backfill_hours * 3600,
        start_now=True,
    )


def _register_ipo_jobs(register: Callable[..., None], settings: Settings) -> None:
    """IPO calendar + EDGAR filings, the major-IPO alert that reads them, and the pricing of
    the IPO cohort the models train on.

    The polls fire on startup so a restart catches up on filings at once. The alert runs
    hourly on its own: it only reads the database, and a separate label keeps a dead source
    and a silent alert apart in `health`. Pricing is a resumable backfill like
    ``index_prices`` — its cadence is the backfill's speed, near-free once it is done.
    """
    from ibkr_trader import ipo_watch

    register(
        "ipo_calendar_poll",
        "ipo_calendar",
        poll_ipo_calendar,
        seconds=settings.poll_ipo_hours * 3600,
        start_now=True,
    )
    register(
        "ipo_filings_poll",
        "ipo_filings",
        poll_ipo_filings,
        seconds=settings.poll_ipo_hours * 3600,
        start_now=True,
    )
    register(
        "ipo_alerts",
        "ipo_alerts",
        lambda: ipo_watch.alert_job(settings),
        seconds=IPO_ALERT_INTERVAL_SECONDS,
    )
    register(
        "ipo_prices_poll",
        "ipo_prices",
        lambda: poll_ipo_prices(settings),
        seconds=settings.poll_ipo_prices_minutes * 60,
    )


def _register_event_jobs(register: Callable[..., None], settings: Settings) -> None:
    """Earnings, dividends, splits, macro calendars and buybacks, through ``register``.

    The calendars (one request or a handful each) fire on startup, so an upcoming date lands
    as soon as `serve` is up. The fundamentals rotation and the buybacks sweep walk the whole
    tracked universe, so they wait for their slot like the archive jobs; fundamentals does it
    a batch an hour (`poll_fundamentals`).
    """
    register(
        "fundamentals_poll",
        "fundamentals",
        lambda: poll_fundamentals(settings),
        seconds=settings.poll_fundamentals_hours * 3600,
    )
    register(
        "earnings_calendar_poll",
        "earnings_calendar",
        lambda: poll_earnings_calendar(settings),
        seconds=settings.poll_earnings_calendar_hours * 3600,
        start_now=True,
    )
    register(
        "macro_poll",
        "macro",
        lambda: run_macro(settings),
        seconds=settings.poll_macro_hours * 3600,
        start_now=True,
    )
    register(
        "buybacks_poll",
        "buybacks",
        poll_buybacks,
        seconds=settings.poll_buybacks_hours * 3600,
    )


def _register_gateway_job(register: Callable[..., None], settings: Settings) -> None:
    """The IB Gateway login watch, through `build_scheduler`'s ``register``.

    start_now: a login that needs approval should reach the owner within minutes of `serve`
    starting, not one full check interval later.
    """
    register(
        "gateway_watch",
        "gateway",
        gateway_watch_job(settings),
        seconds=settings.gateway_check_minutes * 60,
        start_now=True,
    )


def _register_paper_job(register: Callable[..., None], settings: Settings) -> None:
    """The paper-trading loop (``paper.paper_trading_job``), through ``register``.

    Registered unconditionally like the gateway watch: switched off, it records why it never
    trades instead of leaving a stale health entry. It connects only in US market hours.
    """
    from ibkr_trader.paper import paper_trading_job

    register(
        "paper_trading",
        "paper",
        paper_trading_job(settings),
        seconds=settings.paper_check_minutes * 60,
    )


def run_forward_snapshot() -> int:
    """This month's forward snapshot, if it is still owed (``snapshot.take_monthly_snapshot``).

    One session, so a snapshot refused for stale bars rolls back what it upserted.
    """
    from ibkr_trader.backtest import snapshot

    with get_session() as session:
        return snapshot.take_monthly_snapshot(session)


def _register_snapshot_job(register: Callable[..., None]) -> None:
    """The monthly forward-shadow snapshot, through `build_scheduler`'s ``register``.

    Trading-side like the paper job: it reads ``ibkr_trader.signals`` allocators, so it stays
    here in any split. Not start_now: when due it loads every instrument's 550-day window,
    which must not land in a restart's burst of jobs.
    """
    register(
        "forward_snapshot",
        "snapshot",
        run_forward_snapshot,
        seconds=FORWARD_SNAPSHOT_CHECK_SECONDS,
    )


def _first_run(label: str, *, start_now: bool = False, now: datetime | None = None) -> datetime:
    """When a freshly registered job should first fire: its cadence carries over a restart.

    ``start_now`` jobs fire at once. Every other job fires when its record says it is next due
    (``job_health.next_due``), no sooner than ``CATCH_UP_DELAY_SECONDS`` from now -- so a job
    never run before still waits one interval, and one the restart made overdue catches up.
    """
    moment = now or datetime.now(UTC)
    if start_now:
        return moment
    earliest = moment + timedelta(seconds=CATCH_UP_DELAY_SECONDS)
    due = job_health.next_due(label)
    return earliest if due is None else max(due, earliest)


def _parse_daily_at(at: str) -> tuple[int, int]:
    """``"HH:MM"`` (24 h) → ``(hour, minute)``; anything else is refused, naming the setting."""
    hour, sep, minute = at.strip().partition(":")
    if sep and hour.isdigit() and minute.isdigit() and len(minute) == 2:
        if int(hour) < 24 and int(minute) < 60:
            return int(hour), int(minute)
    raise ValueError(f"POLL_PRICES_AT must be HH:MM (24 h, New York time), got {at!r}")


def _daily_trigger(at: str) -> CronTrigger:
    hour, minute = _parse_daily_at(at)
    return CronTrigger(hour=hour, minute=minute, timezone=DAILY_JOB_TIMEZONE)


def _previous_daily_slot(at: str, *, now: datetime) -> datetime:
    """The latest ``at`` on the New York wall clock at or before ``now``, in UTC.

    Stepping back a day happens on the wall clock (an aware ``datetime`` adds days that way),
    so the slot keeps its local time across a DST change.
    """
    hour, minute = _parse_daily_at(at)
    local = now.astimezone(DAILY_JOB_TIMEZONE)
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > local:
        slot -= timedelta(days=1)
    return slot.astimezone(UTC)


def _daily_catch_up_due(label: str, at: str, *, now: datetime | None = None) -> bool:
    """Whether a daily ``at`` job owes a run at startup: its last slot passed with no success
    after it (or it never succeeded), and the next slot is not close enough to cover it."""
    moment = now or datetime.now(UTC)
    previous = _previous_daily_slot(at, now=moment)
    upcoming = (previous.astimezone(DAILY_JOB_TIMEZONE) + timedelta(days=1)).astimezone(UTC)
    if upcoming - moment < DAILY_CATCH_UP_MIN_LEAD:
        return False
    last_success = job_health.snapshot()["jobs"].get(label, {}).get("last_success")
    if not last_success:
        return True
    try:
        return datetime.fromisoformat(last_success) < previous
    except (TypeError, ValueError):
        return True


def _stagger(
    first_runs: Sequence[datetime], spacing: float = STARTUP_STAGGER_SECONDS
) -> list[datetime]:
    """Space first runs at least ``spacing`` seconds apart, keeping their order.

    Each run moves only later, never earlier, and only as far as the run before it forces: the
    start_now jobs and the restart's overdue catch-ups come up one by one instead of together,
    while a job due hours from now keeps its slot. The result is in the input's order.
    """
    gap = timedelta(seconds=spacing)
    staggered = list(first_runs)
    previous: datetime | None = None
    for index in sorted(range(len(staggered)), key=staggered.__getitem__):
        if previous is not None:
            staggered[index] = max(staggered[index], previous + gap)
        previous = staggered[index]
    return staggered


def _add_interval_job(
    scheduler: BlockingScheduler,
    job: Callable[[], None],
    job_id: str,
    seconds: float,
    first_run: datetime,
) -> None:
    """Add ``job`` on an interval, first firing at ``first_run``.

    A run missed while the host slept fires once on wake, not a full interval later:
    APScheduler's default grace is one second, so a desktop that sleeps through a 12 h job's
    slot would otherwise skip it and leave it stale.
    """
    scheduler.add_job(
        job,
        "interval",
        seconds=seconds,
        id=job_id,
        next_run_time=first_run,
        misfire_grace_time=None,
        coalesce=True,
    )


#: A guarded job queued by ``build_scheduler``: (job, job id, interval seconds or a trigger,
#: first run).
_PendingJob = tuple[Callable[[], None], str, float | BaseTrigger, datetime]


def _add_staggered(scheduler: BlockingScheduler, pending: Sequence[_PendingJob]) -> None:
    """Add the queued jobs, their first runs staggered against each other (see ``_stagger``).

    Queued rather than added as registered, because the stagger needs every job's first run.
    A trigger (a daily slot, a one-shot catch-up) gets the same misfire handling as an
    interval job.
    """
    first_runs = _stagger([first_run for *_, first_run in pending])
    for (guarded, job_id, cadence, _), first_run in zip(pending, first_runs, strict=True):
        if isinstance(cadence, BaseTrigger):
            scheduler.add_job(
                guarded,
                cadence,
                id=job_id,
                next_run_time=first_run,
                misfire_grace_time=None,
                coalesce=True,
            )
        else:
            _add_interval_job(scheduler, guarded, job_id, cadence, first_run)


def _register_all(register: Callable[..., None], settings: Settings) -> None:
    """Every job `serve` runs, through ``register`` — the one list `build_scheduler` and
    `job_catalog` both read, so a job added to `serve` is runnable on demand too."""
    _register_text_jobs(register, settings)
    _register_market_data_jobs(register, settings)
    _register_archive_jobs(register, settings)
    _register_gateway_job(register, settings)
    _register_paper_job(register, settings)
    _register_snapshot_job(register)
    _register_ipo_jobs(register, settings)
    _register_event_jobs(register, settings)


def job_catalog(settings: Settings | None = None) -> dict[str, Callable[[], object]]:
    """Every `serve` job by its health label, unguarded and unscheduled (`run-job`).

    Unguarded on purpose: a job run by hand should fail loudly, with its exit code, rather
    than be swallowed and recorded like a scheduled run. Nothing is written to the health
    artifact either — that file describes the scheduler, and this is not it.
    """
    from ibkr_trader.lake import configure_lake

    configure_lake()
    settings = settings or get_settings()
    jobs: dict[str, Callable[[], object]] = {}

    def collect(job_id: str, label: str, job: Callable[[], object], **_: object) -> None:
        jobs[label] = job

    _register_all(collect, settings)
    return jobs


def build_scheduler(
    settings: Settings | None = None,
    scheduler: BlockingScheduler | None = None,
) -> BlockingScheduler:
    """Register the periodic jobs on a scheduler and return it (unstarted, so it's testable)."""
    from ibkr_trader.lake import configure_lake

    # The jobs below drive connectors from the shared data_lake package, which owns no config
    # and no engine. Wire it here too, not only in the CLI callback, so a caller that builds
    # the scheduler directly gets a working one.
    configure_lake()
    settings = settings or get_settings()
    scheduler = scheduler or BlockingScheduler(timezone="UTC")
    artifact_path = getattr(settings, "scheduler_health_file", job_health.DEFAULT_ARTIFACT)
    # Carry the previous process's history forward: a restart is not evidence that anything
    # ingested, and a registry that starts empty reports every job as never-run for a full
    # cadence afterwards.
    job_health.seed_from_artifact(artifact_path)
    scheduled: set[str] = set()
    pending: list[_PendingJob] = []

    def register(
        job_id: str,
        label: str,
        job: Callable[[], object],
        *,
        seconds: float,
        start_now: bool = False,
        at: str = "",
    ) -> None:
        """Queue one guarded job, and tell ``job_health`` what cadence to expect.

        An interval job by default. With ``at`` (``HH:MM``, New York time) it runs daily at
        that wall-clock slot instead, ``seconds`` being the cadence `health` judges it by, and
        ``start_now`` becomes a one-shot ``<job_id>_catch_up`` only when a slot was missed.
        """
        job_health.record_schedule(label, seconds)
        scheduled.add(label)
        guarded = _guard(job, label, scheduler=scheduler, artifact_path=artifact_path)
        if not at:
            pending.append((guarded, job_id, seconds, _first_run(label, start_now=start_now)))
            return
        now = datetime.now(UTC)
        trigger = _daily_trigger(at)
        pending.append((guarded, job_id, trigger, trigger.get_next_fire_time(None, now)))
        if start_now and _daily_catch_up_due(label, at, now=now):
            pending.append((guarded, f"{job_id}_catch_up", DateTrigger(run_date=now), now))

    _register_all(register, settings)
    _add_staggered(scheduler, pending)
    # A job this build no longer registers (renamed or retired) would keep its seeded
    # interval and read `stale` forever, holding `ibkr-trader health` red.
    job_health.forget_unscheduled(scheduled)
    job_health.write_artifact(artifact_path)
    return scheduler


def prepare_database(
    wait_seconds: float,
    *,
    migrate: bool,
    wait: Callable[[float], bool] = wait_for_database,
    upgrade: Callable[[], None] | None = None,
) -> None:
    """Wait for the database, then bring it to the newest migration when ``migrate`` is set.

    The wait comes first: the startup jobs get one shot each and a daily cadence, so firing them
    against a database that is still booting costs a full day of data. A failed wait is not
    fatal, but a failed migration is, and that is deliberate: the deployed container rebuilds
    onto merged code with ``docker compose up -d --build``, and nothing else in that path runs
    ``alembic upgrade head``, so a merged migration never reached the database and the scheduler
    ran models ahead of their schema. Exiting lets ``restart: unless-stopped`` retry and keeps
    the container visibly down rather than quietly writing against the wrong schema.
    """
    if not wait(wait_seconds):
        logger.error("serve: starting anyway; jobs will retry, but check the database")
    if not migrate:
        return
    if upgrade is None:
        from ibkr_trader.db.migrate import upgrade_head

        upgrade = upgrade_head
    logger.info("serve: migrating the database to head")
    upgrade()


def serve(*, migrate: bool = False) -> None:  # pragma: no cover - blocking loop
    """Start the long-running scheduler (blocks). Ctrl-C to stop. Startup is `prepare_database`."""
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    prepare_database(settings.db_wait_seconds, migrate=migrate)
    scheduler = build_scheduler(settings=settings)
    logger.info("serve: starting scheduler with jobs %s", [job.id for job in scheduler.get_jobs()])
    scheduler.start()

"""Keep the set of companies the strategies choose from open: find liquid listings not yet tracked.

Until 2026-12-29 a name could enter the database three ways: S&P 500 membership, a US IPO
since 2013, or a line somebody typed into ``tickers-yahoo.txt``. Every Canadian name came from
that file, and so did none of TSMC, ASML or Shell. This asks Yahoo's screener, once a day, for
every stock on the TSX and the US exchanges, and starts tracking the ones that trade enough.

**One rule for both countries**: the same price floor and the same traded-value floor, in
CAD. Nothing here prefers either side.

It lives here rather than in data-lake because it is a choice of what is worth holding, made
with ``signals.eligibility``'s limits; the prices themselves still come through data-lake's
connector and its shared Yahoo throttle. Once a name has bars, the ordinary ``prices`` job
keeps it current, and a strategy may pick it when it clears the screen on the day.

Left out: Canadian Depositary Receipts (a US company's shares repackaged in Toronto),
preferred shares, a TSX line quoted in USD, and a second listing of a company already tracked.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ibkr_trader.db.models import Instrument, PriceBar
from ibkr_trader.signals.eligibility import EligibilityLimits

logger = logging.getLogger(__name__)

#: Yahoo's region and its exchange codes: the TSX, then Nasdaq's three tiers, NYSE, NYSE American.
MARKETS: dict[str, tuple[str, ...]] = {
    "ca": ("TOR",),
    "us": ("NMS", "NGM", "NCM", "NYQ", "ASE"),
}
PAGE_SIZE = 250  # the most the screener returns at once
MAX_PAGES = 40
#: Shares a day, only to keep the download short. The real floor is traded value.
MIN_SHARES = 10_000
#: Bars fetched for a new name: enough for every feature a decision reads (550 days) with
#: room, without storing decades for two thousand names.
HISTORY_DAYS = 3 * 365

_PREFERRED = re.compile(r"-P[A-Z]?(\.TO)?$")

#: ``(region, offset, min price) -> {"total": int, "quotes": [...]}``
Page = Callable[[str, int, float], dict[str, Any]]


@dataclass(frozen=True)
class Listing:
    symbol: str  # Yahoo's spelling: SHOP.TO, AAPL
    company: str
    traded_cad: float  # average value traded per day
    first_trade: date | None


def yahoo_page(region: str, offset: int, min_price: float) -> dict[str, Any]:
    """One page of Yahoo's stock screener, under data-lake's shared throttle and time limit."""
    import yfinance as yf
    from data_lake.ingestion.market.yahoo_common import (
        DOWNLOAD_TIMEOUT_SECONDS,
        run_within_timeout,
        throttle,
    )

    query = yf.EquityQuery(
        "and",
        [
            yf.EquityQuery("eq", ["region", region]),
            yf.EquityQuery("is-in", ["exchange", *MARKETS[region]]),
            yf.EquityQuery("gte", ["intradayprice", min_price]),
            yf.EquityQuery("gte", ["avgdailyvol3m", MIN_SHARES]),
        ],
    )
    throttle()
    return run_within_timeout(
        lambda: yf.screen(
            query, offset=offset, size=PAGE_SIZE, sortField="intradaymarketcap", sortAsc=False
        ),
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        label=f"screener {region} {offset}",
    )


def _company(quote: dict[str, Any]) -> str:
    return str(quote.get("longName") or quote.get("shortName") or quote["symbol"])


def parse_quote(quote: dict[str, Any], usdcad: float) -> Listing | None:
    """A screener row as a ``Listing``, or None for what is not a plain common stock."""
    symbol = str(quote["symbol"]).upper()
    currency = "CAD" if symbol.endswith(".TO") else "USD"
    if (
        quote.get("quoteType") != "EQUITY"
        or quote.get("currency") != currency
        or _PREFERRED.search(symbol)
        or re.search(r"\bCDR\b", str(quote.get("shortName") or "").upper())
    ):
        return None
    price = float(quote.get("regularMarketPrice") or 0.0)
    shares = float(quote.get("averageDailyVolume3Month") or 0.0)
    ms = quote.get("firstTradeDateMilliseconds")
    # Added to the epoch, not fromtimestamp(): Windows refuses one before 1970.
    first = (datetime(1970, 1, 1) + timedelta(milliseconds=ms)).date() if ms is not None else None
    rate = usdcad if currency == "USD" else 1.0
    return Listing(symbol, _company(quote), price * shares * rate, first)


def fetch_listings(usdcad: float, *, min_price: float, page: Page = yahoo_page) -> list[Listing]:
    """Every common stock on the TSX and the US exchanges.

    A country that lists nothing is an error: treated as an empty market, it would quietly
    leave that country's names to go stale, which is the lopsidedness this exists to end."""
    out: list[Listing] = []
    for region in MARKETS:
        seen = 0
        for number in range(MAX_PAGES):
            answer = page(region, number * PAGE_SIZE, min_price)
            quotes = answer.get("quotes") or []
            seen += len(quotes)
            out += [row for quote in quotes if (row := parse_quote(quote, usdcad))]
            if not quotes or seen >= int(answer.get("total") or 0):
                break
        if not seen:
            raise RuntimeError(f"Yahoo's screener listed no stock at all for region {region!r}")
    return out


def new_listings(
    listings: Iterable[Listing], known: set[str], *, min_traded_cad: float
) -> list[Listing]:
    """The listings to start tracking, most traded first.

    One listing per company: the one that trades more, unless the company is tracked already.
    Holding Royal Bank in Toronto and New York would be one bet counted twice."""
    rows = list(listings)
    tracked = {row.company for row in rows if row.symbol in known}
    best: dict[str, Listing] = {}
    for row in sorted(rows, key=lambda r: (-r.traded_cad, r.symbol)):
        if (
            row.symbol not in known
            and row.company not in tracked
            and row.traded_cad >= min_traded_cad
        ):
            best.setdefault(row.company, row)
    return list(best.values())


def known_symbols(session: Session) -> set[str]:
    """Yahoo's spelling of every stored instrument, priced or not.

    One stored without Yahoo bars counts too: it can be a dead company whose ticker a new one
    took over, and the new one's prices must not be appended to it."""
    from data_lake.ingestion.market.yahoo_common import yahoo_symbol

    return {yahoo_symbol(i) for i in session.scalars(select(Instrument))}


def latest_usdcad(session: Session, now: datetime) -> float:
    rate = session.scalar(
        select(PriceBar.close)
        .join(Instrument, Instrument.id == PriceBar.instrument_id)
        .where(Instrument.symbol == "USDCAD", PriceBar.ts >= now - timedelta(days=45))
        .order_by(PriceBar.ts.desc())
        .limit(1)
    )
    if not rate:
        raise RuntimeError("no USDCAD bar in the last 45 days, so traded value has no currency")
    return float(rate)


def track(listing: Listing, today: date) -> int:
    """Store the listing's recent bars, its name and the day it first traded."""
    from data_lake.ingestion.market.listing_dates import lower_listed_on
    from data_lake.ingestion.market.yahoo import YahooConnector
    from data_lake.ingestion.market.yahoo_common import get_instrument

    from ibkr_trader.db.session import get_session

    since = today - timedelta(days=HISTORY_DAYS)
    count = YahooConnector().fetch(symbol=listing.symbol, date_from=since.isoformat())
    with get_session() as session:
        instrument = get_instrument(session, listing.symbol)
        if instrument is not None:
            instrument.name = instrument.name or listing.company[:256]
            # The bars start HISTORY_DAYS ago; without this an old company would pass for one
            # listed that day.
            lower_listed_on(instrument, listing.first_trade)
    return count


def find_new(
    *, min_traded_cad: float, now: datetime | None = None, page: Page = yahoo_page
) -> list[Listing]:
    """Every listing worth tracking that is not tracked yet, most traded first."""
    from ibkr_trader.db.session import get_session

    with get_session() as session:
        known = known_symbols(session)
        usdcad = latest_usdcad(session, now or datetime.now(tz=UTC))
    rows = fetch_listings(usdcad, min_price=EligibilityLimits().min_price, page=page)
    return new_listings(rows, known, min_traded_cad=min_traded_cad)

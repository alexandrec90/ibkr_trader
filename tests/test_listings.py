"""Finding stocks worth tracking: the screener, the database and the price connector stubbed."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ibkr_trader import listings
from ibkr_trader.db.models import Base, Instrument, PriceBar

NOW = datetime(2026, 12, 29, tzinfo=UTC)


@pytest.fixture
def session(monkeypatch) -> Session:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as value:

        @contextmanager
        def same_session():
            yield value

        monkeypatch.setattr("ibkr_trader.db.session.get_session", same_session)
        yield value


def _quote(symbol: str, name: str, **changes) -> dict:
    return {
        "symbol": symbol,
        "shortName": name.upper(),
        "longName": name,
        "quoteType": "EQUITY",
        "currency": "CAD" if symbol.endswith(".TO") else "USD",
        "regularMarketPrice": 50.0,
        "averageDailyVolume3Month": 1_000_000,
        "firstTradeDateMilliseconds": 0,
        **changes,
    }


def _listing(symbol: str, company: str, traded: float) -> listings.Listing:
    return listings.Listing(symbol, company, traded, None)


def test_a_quote_becomes_a_listing_valued_in_cad():
    us = listings.parse_quote(_quote("TSM", "TSMC"), 1.4)
    assert us == listings.Listing("TSM", "TSMC", 70_000_000.0, date(1970, 1, 1))
    assert listings.parse_quote(_quote("T.TO", "TELUS"), 1.4).traded_cad == 50_000_000.0


def test_a_company_listed_before_1970_keeps_its_date():
    old = _quote("KO", "Coca-Cola", firstTradeDateMilliseconds=-252_322_200_000)
    assert listings.parse_quote(old, 1.4).first_trade == date(1962, 1, 2)


@pytest.mark.parametrize(
    "quote",
    [
        _quote("GOOG.TO", "Alphabet Inc.", shortName="ALPHABET CDR (CAD HEDGED)"),
        _quote("BAC-PL", "Bank of America"),
        _quote("GO-U.TO", "Quoted in USD", currency="USD"),
        _quote("SPY", "SPDR", quoteType="ETF"),
    ],
)
def test_what_is_not_a_plain_common_stock_is_left_out(quote):
    assert listings.parse_quote(quote, 1.4) is None


def test_income_trusts_and_share_classes_are_common_stock():
    for symbol in ("REI-UN.TO", "BBD-B.TO", "BRK-B"):
        assert listings.parse_quote(_quote(symbol, symbol), 1.4) is not None


def test_every_page_of_both_countries_is_read_under_one_rule():
    asked = []

    def page(region, offset, min_price):
        asked.append((region, offset, min_price))
        suffix = ".TO" if region == "ca" else ""
        total = {"ca": 1, "us": 300}[region]
        count = min(listings.PAGE_SIZE, total - offset)
        names = [f"S{offset + i}{suffix}" for i in range(count)]
        return {"total": total, "quotes": [_quote(n, n) for n in names]}

    assert len(listings.fetch_listings(1.4, min_price=5.0, page=page)) == 301
    assert asked == [("ca", 0, 5.0), ("us", 0, 5.0), ("us", 250, 5.0)]


def test_a_country_that_lists_nothing_fails_the_run():
    def page(region, offset, min_price):
        return {"total": 1, "quotes": [_quote("RY.TO", "Royal")]} if region == "ca" else {}

    with pytest.raises(RuntimeError, match="'us'"):
        listings.fetch_listings(1.4, min_price=5.0, page=page)


def test_new_listings_are_one_per_company_and_most_traded_first():
    rows = [
        _listing("SMALL", "Small", 1e6),
        _listing("SHOP.TO", "Shopify", 4e8),
        _listing("SHOP", "Shopify", 9e8),
        _listing("RY.TO", "Royal Bank", 8e8),
        _listing("RY", "Royal Bank", 9e9),
        _listing("T.TO", "TELUS", 1e8),
        _listing("T", "AT&T", 2e9),
    ]
    found = listings.new_listings(rows, {"RY.TO", "T"}, min_traded_cad=5e6)
    # RY is tracked in Toronto already; T.TO is not AT&T; Shopify by its busier listing.
    assert [row.symbol for row in found] == ["SHOP", "T.TO"]


def _usdcad(session: Session, day: datetime) -> None:
    pair = Instrument(symbol="USDCAD", exchange="IDEALPRO", currency="CAD", sec_type="CASH")
    session.add(pair)
    session.flush()
    session.add(
        PriceBar(
            instrument_id=pair.id,
            ts=day,
            bar_size="1 day",
            source="yahoo",
            what_to_show="TRADES",
            open=1.4,
            high=1.4,
            low=1.4,
            close=1.4,
            volume=0,
        )
    )
    session.flush()


def test_find_new_never_reuses_a_dead_companys_ticker(session: Session):
    _usdcad(session, NOW - timedelta(days=1))
    session.add(Instrument(symbol="DEAD", exchange="SMART", currency="USD"))  # no bars at all
    session.flush()

    def page(region, offset, min_price):
        quotes = {"ca": [_quote("T.TO", "TELUS")], "us": [_quote("DEAD", "New Company")]}[region]
        return {"total": 1, "quotes": quotes}

    found = listings.find_new(min_traded_cad=5e6, now=NOW, page=page)
    assert [row.symbol for row in found] == ["T.TO"]


def test_known_symbols_are_in_yahoos_spelling_priced_or_not(session: Session):
    assert listings.known_symbols(session) == set()
    _usdcad(session, NOW)
    session.add(Instrument(symbol="RY", exchange="TSX", currency="CAD"))  # no bars at all
    session.flush()
    assert listings.known_symbols(session) == {"USDCAD", "RY.TO"}


def test_a_stale_exchange_rate_stops_the_run(session: Session):
    _usdcad(session, NOW - timedelta(days=60))
    with pytest.raises(RuntimeError, match="USDCAD"):
        listings.latest_usdcad(session, NOW)


def test_track_stores_recent_bars_and_when_the_company_first_traded(session, monkeypatch):
    from data_lake.ingestion.market.yahoo import YahooConnector

    asked = {}

    def fetch(self, **kwargs):
        asked.update(kwargs)
        session.add(Instrument(symbol="T", exchange="TSX", currency="CAD"))
        session.flush()
        return 750

    monkeypatch.setattr(YahooConnector, "fetch", fetch)
    listing = listings.Listing("T.TO", "TELUS Corporation", 1e8, date(1999, 2, 1))

    assert listings.track(listing, date(2026, 12, 29)) == 750
    assert asked == {"symbol": "T.TO", "date_from": "2023-12-30"}
    row = session.query(Instrument).filter_by(symbol="T").one()
    assert (row.name, row.listed_on) == ("TELUS Corporation", date(1999, 2, 1))


def test_yahoo_page_asks_for_one_country_under_the_shared_throttle(monkeypatch):
    import yfinance
    from data_lake.ingestion.market import yahoo_common

    throttled, asked = [], {}

    def screen(query, **kwargs):
        asked.update(kwargs, query=str(query.to_dict()))
        return {"total": 0, "quotes": []}

    monkeypatch.setattr(yahoo_common, "throttle", lambda: throttled.append(1))
    monkeypatch.setattr(yfinance, "screen", screen)

    assert listings.yahoo_page("ca", 250, 5.0) == {"total": 0, "quotes": []}
    assert throttled == [1] and asked["offset"] == 250
    assert "TOR" in asked["query"] and "NYQ" not in asked["query"]

"""Application settings, loaded from environment / .env (pydantic-settings).

Safety model: ENVIRONMENT defaults to "paper". Anything that can transmit a real order
must call `settings.assert_trading_allowed()` first — going live requires BOTH
ENVIRONMENT=live and LIVE_TRADING_ACKNOWLEDGED=true.
"""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from ibkr_trader.accounts import AccountType


class PaperTradingSettings(BaseSettings):
    """The paper-trading loop (serve job "paper", see paper.py) and its risk limits.

    A base of ``Settings``, so every field is read the same way (``PAPER_CAPITAL_CAD`` …).
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Off by default: it transmits orders to the DU paper account, and needs the gateway
    # running with READ_ONLY_API=no.
    paper_trading_enabled: bool = False
    paper_strategy: str = "momentum_lt"
    # The book the strategy manages inside the (much larger) paper account, in CAD. The
    # per-order / per-day / per-position caps below are sized from it: change them together.
    paper_capital_cad: float = 100_000.0
    paper_check_minutes: int = 15
    # Refuse to rebalance on bars older than this (calendar days): a stopped ingestion job must
    # not quietly trade last week's prices. 4 covers a long weekend.
    paper_max_bar_age_days: int = 4
    paper_max_order_cad: float = 25_000.0  # one order; 20% cap of 100k plus drift room
    paper_max_daily_cad: float = 210_000.0  # all orders in a UTC day; a full turnover is 200k
    paper_max_position_cad: float = 30_000.0  # one symbol after the order fills
    # Emergency stop for every order path: either the flag or the file's existence refuses all
    # orders. In the app container the file is /app/logs/TRADING_HALT (the applogs volume).
    trading_halted: bool = False
    trading_halt_file: str = "logs/TRADING_HALT"


class ArchiveSettings(BaseSettings):
    """Where cold data goes and when (docs/operations/remote-archive.md).

    A base of ``Settings``, so every field is read the same way (``ARCHIVE_BACKEND`` …).
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Cold-data archive: intraday bars + scored raw payloads are
    # offloaded as Parquet to object storage to keep the local DB small. "s3" covers any
    # S3-compatible service (Cloudflare R2, Backblaze B2, MinIO); "local" is a plain directory.
    #
    # These defaults stay "none"/"archive" while .env.example ships local + the sibling lake's
    # pooled tree: the relative path only resolves next to a data-lake checkout, and CI, the
    # container image and a fresh clone have none. An install opts in through .env, where the
    # path can be checked; a default that silently wrote to a wrong relative directory could
    # not be. See docs/operations/remote-archive.md for the local-vs-R2 trade.
    archive_backend: Literal["none", "local", "s3"] = "none"
    archive_local_dir: str = "archive"
    archive_s3_bucket: str = ""
    archive_s3_endpoint_url: str = ""  # e.g. https://<account-id>.r2.cloudflarestorage.com
    archive_s3_region: str = "auto"  # R2 uses the literal region "auto"
    archive_s3_access_key_id: str = ""
    archive_s3_secret_access_key: str = ""
    archive_s3_prefix: str = ""  # optional key prefix inside the bucket
    # Offload cadence and windows for the `serve` archive jobs. Both jobs no-op unless
    # archive_backend is configured, so these are inert on a default install.
    #
    # archive_bars_older_than_days is the hot/cold boundary: intraday bars older than it leave
    # Postgres for the archive. It bounds the *database*; it only bounds the disk when the
    # backend is remote, since a local archive keeps the bytes on the same drive. 90 rather
    # than a year because intraday history is exactly the bulk nothing in the hot path reads —
    # the trainer and backtester use daily bars, which are never archived. Restore before
    # training an intraday model (`archive restore-bars`).
    archive_bars_older_than_days: int = 90
    archive_bars_hours: int = 24
    # Grace on fetched_at before a *scored* payload's raw blob is offloaded. Unlike pruning
    # this is reversible (`archive restore-raw`), so the grace only needs to cover reprocessing
    # you would notice quickly.
    archive_raw_min_age_days: int = 30
    archive_raw_hours: int = 24


class Settings(PaperTradingSettings, ArchiveSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: Literal["dev", "paper", "live"] = "paper"
    live_trading_acknowledged: bool = False

    # PostgreSQL
    # host port 5433: the compose file maps the container's 5432 there (5432 is taken locally)
    database_url: str = "postgresql+psycopg://trader:trader@127.0.0.1:5433/ibkr_trader"

    # IBKR
    ibkr_host: str = "127.0.0.1"
    ibkr_port: int = 4004  # gnzsnz ib-gateway docker paper port; native Gateway paper = 4002
    ibkr_client_id: int = 1
    # A paper account is a separate simulated account, not one of the funded accounts below.
    # Keep the old singular name as a temporary fallback for existing private .env files.
    ibkr_paper_account: str = ""  # paper account IDs start with "DU"
    ibkr_account: str = ""  # deprecated: use IBKR_PAPER_ACCOUNT
    # Funded-account references. These are deliberately never selected for execution while
    # the project is paper-only; they document the logical account mapping for future work.
    ibkr_margin_account: str = ""  # non-registered individual margin account
    ibkr_rrsp_account: str = ""
    ibkr_tfsa_account: str = ""
    ibkr_fhsa_account: str = ""
    ibkr_lira_account: str = ""

    # Data-source credentials
    newsapi_key: str = ""
    finnhub_key: str = ""
    alpha_vantage_key: str = ""
    fmp_key: str = ""
    # Questrade personal-app refresh token (advisory/questrade.py). Single-use: each run
    # redeems it and rewrites this line of .env with the replacement, so it must live in
    # .env, not only in the shell environment. Read-only access; nothing places orders.
    questrade_token: str = ""
    # The PC that holds the one token and logs in for every other (advisory/session.py): the
    # one that is always on. Blank: this PC uses the token in its own .env.
    questrade_host: str = "desktop-b9fc8vp"
    # `ibkr-trader ui` (web/app.py) listens on 127.0.0.1 only, on this port. 8001 is the
    # `app` base (8000) plus this checkout's slot (1) in devkit's ports.toml registry.
    ui_port: int = 8001

    # Ingestion defaults. Social posts (Reddit, X) need no credentials here: social-scraper
    # collects them and exports to the archive, which the `social` poll reads back.
    # Google Trends search terms (brand/company names, not tickers). Empty => trends poll no-ops.
    trends_keywords: list[str] = []
    # Preferred over trends_keywords when the file exists: 'TICKER,search term' lines tying
    # each Trends series to a tickers.txt symbol (see trends-keywords.txt).
    trends_mapping_file: str = "trends-keywords.txt"

    # `serve` scheduler cadence — periodic ingestion + raw pruning. All opt-in via `serve`;
    # nothing here runs unless the long-running process is started.
    poll_social_minutes: int = 30
    poll_finnhub_news_hours: int = 6
    poll_trends_hours: int = 24
    prune_raw_hours: int = 24
    # Grace on fetched_at before a scored row's raw is dropped; 0 = drop as soon as scored.
    prune_raw_min_age_days: int = 0
    # Universe the finnhub-news poll iterates (one symbol per line).
    news_universe_file: str = "tickers.txt"
    # Spacing between finnhub-news calls in the poll; ~1.1 s keeps us under the free 60 req/min.
    finnhub_request_spacing_seconds: float = 1.1
    # Finnhub history backfill (serve job): walks company news backwards from the oldest stored
    # article to a rolling floor of today - FINNHUB_BACKFILL_DAYS (free tier serves ~1 year).
    # Self-healing: once a symbol's history reaches the floor the job costs zero requests, so a
    # daily cadence is cheap. The per-run request budget defers any remainder to the next run.
    finnhub_backfill_hours: int = 24
    finnhub_backfill_days: int = 365
    finnhub_backfill_chunk_days: int = 30
    finnhub_backfill_max_requests: int = 2000
    # Sentiment scorer and cadence for rows where sentiment IS NULL (news + social). FinBERT
    # loads from the local HF cache only; populate it with `ibkr-trader sentiment download`.
    sentiment_model: Literal["vader", "finbert"] = "vader"
    # Scoring also
    # unlocks raw-payload pruning, so this indirectly bounds disk usage.
    score_sentiment_minutes: int = 60
    # Daily-bar refresh: incremental Yahoo fetch for every yahoo-tracked instrument plus FX
    # pairs from FMP. Runs daily at this HH:MM New York time — after the 16:00 US/TSX close,
    # so the newest stored bar is a finished session — and at startup only when a slot was missed.
    poll_prices_at: str = "18:00"
    fx_pairs: list[str] = ["USDCAD"]
    # NewsAPI batch poll. Free tier is ~100 requests/day with articles delayed 24 h, so a 12 h
    # cadence is the useful maximum: the per-symbol freshness skip means a second daily run
    # costs almost nothing, while the budget keeps one run from eating the day's quota.
    poll_newsapi_hours: int = 12
    newsapi_mapping_file: str = "news-keywords.txt"
    newsapi_refresh_after_hours: float = 12.0
    newsapi_max_requests: int = 90
    # Point-in-time S&P 500 universe (docs/registered-account-strategy.md §Point-in-time
    # universe). Membership spans come from the free fja05680/sp500 list; each span is then
    # priced from Yahoo, or — for members that later died — from Tiingo's free tier, which
    # keeps delisted US tickers. TIINGO_API_KEY is optional: without it dead members stay
    # unpriced and the coverage report says how many.
    tiingo_api_key: str = ""
    # Ledger of Tiingo's free-tier budget (500 symbols/month, 50 req/h, 1000/day), so the
    # backfill spreads itself over as many months as it needs instead of tripping the limits.
    tiingo_usage_file: str = "logs/tiingo-usage.json"
    # First decision date the universe must be priced for (bars load from a year earlier).
    index_universe_since: str = "2010-01-04"
    poll_index_membership_hours: int = 24
    poll_index_prices_minutes: int = 60
    # Yahoo probes per index-prices run: at the shared 2 s Yahoo spacing, 60 is ~3-4 min.
    index_prices_max_yahoo: int = 60
    # Stocks to start tracking (ibkr_trader.listings): every TSX and US common stock trading at
    # least this much a day, in CAD, at most so many new ones a run. Each one kept adds a
    # request to the nightly price poll; at 5 M there were 1,686 to add on 2026-12-29.
    poll_listings_hours: int = 24
    listings_min_traded_cad: float = 5_000_000.0
    listings_max_new: int = 150
    # Where `serve` writes per-job outcomes, and how long it waits for the database before
    # firing the startup jobs. See scheduler.wait_for_database and job_health.
    scheduler_health_file: str = "logs/scheduler-health.json"
    db_wait_seconds: float = 120.0
    # Gateway login watch (serve job, see gateway_watch.py): a read-only probe of the IB Gateway
    # that alerts the owner when the login needs a human. Alerts go through devkit's vendored
    # sender (devkit_notify.py), whose topic is the machine's DEVKIT_NTFY_TOPIC, not a setting
    # here: every app on the PC alerts the same phone and desktop. The client ID
    # must differ from IBKR_CLIENT_ID, or the probe would kick the trading connection off.
    # Off by default: nothing in `serve` trades yet (IbkrBroker places no orders), so the
    # gateway container is left stopped to save ~300 MB of the shared Docker VM, and a watch
    # against a stopped gateway would hold `health` red. Turn it on with the gateway.
    gateway_watch_enabled: bool = False
    gateway_check_minutes: int = 5
    gateway_check_client_id: int = 99
    gateway_alert_after_failures: int = 2
    gateway_alert_repeat_hours: float = 2.0
    # IPO collection + alerts (serve jobs, see ipo_watch.py). EDGAR refuses undeclared
    # automated clients: SEC_USER_AGENT must name you and a contact address, e.g.
    # "Jane Doe jane@example.com". Empty => the EDGAR filings poll fails loudly in `health`.
    sec_user_agent: str = ""
    poll_ipo_hours: int = 6
    # The IPO cohort models train on: Finnhub's priced deals since this date, priced like the
    # index universe (Yahoo probes per run; dead names from Tiingo under its shared ledger).
    ipo_universe_since: str = "2013-01-01"
    poll_ipo_prices_minutes: int = 60
    ipo_prices_max_yahoo: int = 60
    # A watched name alerts at every stage; anything else alerts only when the IPO calendar puts
    # the deal at IPO_ALERT_MIN_DEAL_USD or more (0 turns the size rule off). Names match on
    # whole words, so list the legal name too when it differs from the brand.
    ipo_watchlist: list[str] = [
        "Anthropic",
        "OpenAI",
        "SpaceX",
        "Space Exploration Technologies",
        "Discord",
        "Stripe",
        "Databricks",
    ]
    ipo_alert_min_deal_usd: float = 1_000_000_000.0
    ipo_alert_stages: list[str] = ["filed", "expected", "priced", "withdrawn"]
    ipo_alert_ledger_file: str = "logs/ipo-alerts.json"
    # Market events (serve jobs, see scheduler._register_event_jobs), historical and upcoming.
    # Yahoo corporate data (earnings, dividends, splits, statements) is ~11 throttled requests
    # a symbol: a day's slice (FUNDAMENTALS_ROTATION_DAYS) goes in runs of
    # FUNDAMENTALS_BATCH_SYMBOLS (~20 min) that finish between restarts (`poll_fundamentals`).
    poll_fundamentals_hours: int = 1
    fundamentals_rotation_days: int = 7
    fundamentals_batch_symbols: int = 60
    # Finnhub's market-wide earnings calendar (free tier: a month back, upcoming ahead) catches
    # a re-dated report between rotations. Uses FINNHUB_KEY.
    poll_earnings_calendar_hours: int = 24
    earnings_calendar_days_ahead: int = 90
    # Macro: rates and the US data-release calendar from FRED (free key at
    # fred.stlouisfed.org/docs/api/api_key.html), the FOMC meeting calendar from the Federal
    # Reserve, and the Bank of Canada's policy rate and announcement schedule (both keyless).
    # Empty FRED_API_KEY => the FRED half of the macro job fails loudly in `health`.
    fred_api_key: str = ""
    poll_macro_hours: int = 24
    # Fed funds effective + target range, Treasury 3m/2y/10y, CPI, core CPI, unemployment,
    # payrolls.
    fred_series: list[str] = [
        "DFF",
        "DFEDTARU",
        "DFEDTARL",
        "DGS3MO",
        "DGS2",
        "DGS10",
        "CPIAUCSL",
        "CPILFESL",
        "UNRATE",
        "PAYEMS",
    ]
    # FRED release ids whose past and scheduled dates are kept: CPI (10), retail sales (9),
    # PPI (46), Employment Situation (50), GDP (53), Personal Income and Outlays / PCE (54).
    fred_release_ids: list[int] = [10, 9, 46, 50, 53, 54]
    # Buybacks: repurchase cash, shares repurchased and authorised programme size from SEC XBRL
    # company facts (10-K/10-Q, keyless; uses SEC_USER_AGENT). Filings are quarterly, so weekly.
    poll_buybacks_hours: int = 168

    # Registered-account long-term strategy defaults.
    # These are env-overridable deployment defaults; a backtest run pins its own values into
    # backtest_runs.params. Account type is a per-run choice (rrsp|tfsa|fhsa|lira|nonreg).
    base_currency: str = "CAD"  # everything is reported in CAD; US holdings carry FX risk
    default_account: str = "tfsa"
    annual_trade_budget: int = 100  # per account, buys + sells (hard cap; cost fn does the work)
    rebalance_band: float = 0.05  # only trade a name whose target weight drifts past this
    min_price: float = 5.0  # penny-stock floor for eligibility
    min_avg_dollar_volume: float = 1_000_000.0  # liquidity floor (CAD) for eligibility
    us_dividend_yield_assumption: float = 0.015  # for the withholding-drag approximation
    churn_penalty_bps: float = 10.0  # extra soft cost on turnover (the low-turnover lever)
    fx_conversion_bps: float = 20.0  # CAD<->USD conversion spread when shifting currency mix
    benchmark_symbol: str = "XEQT"  # buy-and-hold comparison
    ml_lt_model_dir: str = "models/ml_lt"  # trained ml_lt artifacts (<vN>/ dirs + latest marker)

    def configured_live_accounts(self) -> dict[AccountType, str]:
        """Return non-empty funded-account references keyed by the strategy account type.

        This is configuration metadata only. Order paths must use
        :meth:`ibkr_execution_account`, which refuses to return these IDs while this project is
        paper-only.
        """
        accounts = {
            AccountType.NONREG: self.ibkr_margin_account.strip(),
            AccountType.RRSP: self.ibkr_rrsp_account.strip(),
            AccountType.TFSA: self.ibkr_tfsa_account.strip(),
            AccountType.FHSA: self.ibkr_fhsa_account.strip(),
            AccountType.LIRA: self.ibkr_lira_account.strip(),
        }
        configured = {account: account_id for account, account_id in accounts.items() if account_id}
        if len(set(configured.values())) != len(configured):
            raise RuntimeError("Each configured IBKR funded account ID must be unique.")
        return configured

    def configured_live_account_for(self, account: AccountType | str) -> str:
        """Resolve a funded-account reference without authorizing it for execution."""
        account_type = AccountType(account)
        try:
            return self.configured_live_accounts()[account_type]
        except KeyError:
            env_name = {
                AccountType.NONREG: "IBKR_MARGIN_ACCOUNT",
                AccountType.RRSP: "IBKR_RRSP_ACCOUNT",
                AccountType.TFSA: "IBKR_TFSA_ACCOUNT",
                AccountType.FHSA: "IBKR_FHSA_ACCOUNT",
                AccountType.LIRA: "IBKR_LIRA_ACCOUNT",
            }[account_type]
            raise RuntimeError(f"{env_name} is not configured.") from None

    def ibkr_execution_account(self, account: AccountType | str) -> str:
        """Return the safe IBKR order target for a logical account type.

        IBKR supplies a separate simulated account. RRSP/TFSA/FHSA tax behavior is modelled by
        this application; selecting one of those logical types must not route a paper order to
        the similarly named funded account.
        """
        AccountType(account)  # validate the caller's logical account value
        self.assert_trading_allowed()
        if self.environment != "paper":
            raise RuntimeError("IBKR live-account routing is disabled; use the paper environment.")

        paper_account = self.ibkr_paper_account.strip()
        legacy_account = self.ibkr_account.strip()
        if paper_account and legacy_account and paper_account != legacy_account:
            raise RuntimeError(
                "IBKR_PAPER_ACCOUNT and deprecated IBKR_ACCOUNT disagree; keep only "
                "IBKR_PAPER_ACCOUNT."
            )
        account_id = paper_account or legacy_account
        if not account_id:
            raise RuntimeError("IBKR_PAPER_ACCOUNT is not configured.")
        if not account_id.upper().startswith("DU"):
            raise RuntimeError(
                "IBKR_PAPER_ACCOUNT must be a simulated account ID starting with DU."
            )
        return account_id

    def assert_trading_allowed(self) -> None:
        """Guard called before any order is transmitted to the broker."""
        if self.environment == "live" and not self.live_trading_acknowledged:
            raise RuntimeError("ENVIRONMENT=live but LIVE_TRADING_ACKNOWLEDGED is not true.")
        if self.environment == "dev":
            raise RuntimeError("Trading is disabled in ENVIRONMENT=dev (use paper).")


@lru_cache
def get_settings() -> Settings:
    return Settings()

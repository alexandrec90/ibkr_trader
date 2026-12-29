import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from ibkr_trader import job_health, scheduler


def _settings(**overrides):
    base = dict(
        poll_newsapi_hours=12,
        newsapi_mapping_file="",
        newsapi_refresh_after_hours=12.0,
        newsapi_max_requests=90,
        scheduler_health_file="",
        db_wait_seconds=120.0,
        poll_social_minutes=30,
        poll_finnhub_news_hours=6,
        poll_trends_hours=24,
        prune_raw_hours=24,
        prune_raw_min_age_days=0,
        news_universe_file="tickers.txt",
        finnhub_request_spacing_seconds=1.1,
        finnhub_backfill_hours=24,
        finnhub_backfill_days=365,
        finnhub_backfill_chunk_days=30,
        finnhub_backfill_max_requests=2000,
        score_sentiment_minutes=60,
        poll_prices_at="18:00",
        fx_pairs=["USDCAD"],
        trends_keywords=[],
        trends_mapping_file="",
        archive_backend="none",
        archive_bars_older_than_days=90,
        archive_bars_hours=24,
        archive_raw_min_age_days=30,
        archive_raw_hours=24,
        tiingo_api_key="",
        tiingo_usage_file="logs/tiingo-usage.json",
        index_universe_since="2010-01-04",
        poll_index_membership_hours=24,
        poll_index_prices_minutes=60,
        index_prices_max_yahoo=60,
        poll_listings_hours=24,
        listings_min_traded_cad=5_000_000.0,
        listings_max_new=2,
        # Off by default here: build_scheduler only registers jobs, and these tests must never
        # be one refactor away from a real socket.
        gateway_watch_enabled=False,
        gateway_check_minutes=5,
        paper_trading_enabled=False,  # same reason: never one refactor away from an order
        paper_check_minutes=15,
        poll_ipo_hours=6,
        ipo_universe_since="2013-01-01",
        poll_ipo_prices_minutes=60,
        ipo_prices_max_yahoo=60,
        poll_fundamentals_hours=24,
        fundamentals_rotation_days=7,
        fundamentals_batch_symbols=1000,
        poll_earnings_calendar_hours=24,
        earnings_calendar_days_ahead=90,
        poll_macro_hours=24,
        fred_series=["DFF"],
        fred_release_ids=[10],
        poll_buybacks_hours=168,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_build_scheduler_registers_all_jobs_with_configured_intervals():
    sched = scheduler.build_scheduler(settings=_settings())
    jobs = {job.id: job for job in sched.get_jobs()}
    # The prices catch-up is a one-shot that exists only after a missed slot (tested below).
    assert set(jobs) - {"prices_poll_catch_up"} == {
        "social_poll",
        "finnhub_news_poll",
        "newsapi_poll",
        "trends_poll",
        "prune_raw",
        "finnhub_backfill",
        "sentiment_score",
        "prices_poll",
        "index_membership_poll",
        "index_prices_poll",
        "listings_poll",
        "archive_bars",
        "archive_raw",
        "gateway_watch",
        "paper_trading",
        "forward_snapshot",
        "ipo_calendar_poll",
        "ipo_filings_poll",
        "ipo_alerts",
        "ipo_prices_poll",
        "fundamentals_poll",
        "earnings_calendar_poll",
        "macro_poll",
        "buybacks_poll",
    }
    assert jobs["social_poll"].trigger.interval == timedelta(minutes=30)
    assert jobs["paper_trading"].trigger.interval == timedelta(minutes=15)
    assert jobs["forward_snapshot"].trigger.interval == timedelta(hours=6)
    assert jobs["ipo_prices_poll"].trigger.interval == timedelta(minutes=60)
    assert jobs["fundamentals_poll"].trigger.interval == timedelta(hours=24)
    assert jobs["earnings_calendar_poll"].trigger.interval == timedelta(hours=24)
    assert jobs["macro_poll"].trigger.interval == timedelta(hours=24)
    assert jobs["buybacks_poll"].trigger.interval == timedelta(hours=168)
    assert jobs["index_membership_poll"].trigger.interval == timedelta(hours=24)
    assert jobs["index_membership_poll"].next_run_time is not None  # spans first, on startup
    assert jobs["index_prices_poll"].trigger.interval == timedelta(minutes=60)
    assert jobs["finnhub_news_poll"].trigger.interval == timedelta(hours=6)
    assert jobs["newsapi_poll"].trigger.interval == timedelta(hours=12)
    assert jobs["trends_poll"].trigger.interval == timedelta(hours=24)
    assert jobs["prune_raw"].trigger.interval == timedelta(hours=24)
    assert jobs["finnhub_backfill"].trigger.interval == timedelta(hours=24)
    assert jobs["sentiment_score"].trigger.interval == timedelta(minutes=60)
    assert str(jobs["prices_poll"].trigger.timezone) == "America/New_York"
    assert jobs["archive_bars"].trigger.interval == timedelta(hours=24)
    assert jobs["archive_raw"].trigger.interval == timedelta(hours=24)


def test_the_forward_snapshot_does_not_fire_on_startup():
    """When it is due it loads 550 days of bars for every instrument; that must not land in
    the burst of jobs a restart fires."""
    job_health.reset()
    before = datetime.now(UTC)
    sched = scheduler.build_scheduler(settings=_settings())
    job = {job.id: job for job in sched.get_jobs()}["forward_snapshot"]
    assert job.next_run_time >= before + timedelta(hours=6)


def test_the_forward_snapshot_job_takes_the_month_in_one_session(monkeypatch):
    """One session, so a refused snapshot (stale bars) rolls back everything it upserted."""
    sessions = []

    @contextmanager
    def fake_session():
        sessions.append(object())
        yield sessions[-1]

    taken = []
    monkeypatch.setattr(scheduler, "get_session", fake_session)
    monkeypatch.setattr(
        "ibkr_trader.backtest.snapshot.take_monthly_snapshot",
        lambda session: taken.append(session) or 7,
    )

    assert scheduler.run_forward_snapshot() == 7
    assert taken == sessions and len(sessions) == 1


def test_archive_jobs_are_registered_even_when_the_backend_is_off():
    """They no-op internally rather than going unregistered.

    ``job_health`` seeds itself from the previous run's artifact, so a job that disappears from
    the registration list keeps its recorded ``interval_seconds`` and is reported ``stale``
    forever. Registering unconditionally is what keeps that from happening.
    """
    sched = scheduler.build_scheduler(settings=_settings(archive_backend="none"))
    jobs = {job.id for job in sched.get_jobs()}
    assert {"archive_bars", "archive_raw"} <= jobs


def test_archive_jobs_do_not_fire_on_startup():
    """A first run against an undrained backlog is heavy (one transaction, whole batch in
    memory); it must not land while the process is still coming up."""
    job_health.reset()
    before = datetime.now(UTC)
    sched = scheduler.build_scheduler(settings=_settings(archive_backend="local"))
    jobs = {job.id: job for job in sched.get_jobs()}
    # Never run before, so each waits one full interval, exactly as an unseeded job always has.
    assert jobs["archive_bars"].next_run_time >= before + timedelta(hours=24)
    assert jobs["archive_raw"].next_run_time >= before + timedelta(hours=24)


def test_a_restart_does_not_push_a_job_a_full_interval_out(tmp_path):
    """ibkr_trader's collector check on 2026-10-05: `newsapi` (12 h) last succeeded at 11:17,
    `serve` restarted at 12:30 and scheduled its next run for 00:30 -- one interval after the
    restart, not after the run -- so `health` read it stale on a cadence it had kept. A job
    that is due resumes on its own clock."""
    artifact = tmp_path / "health.json"
    job_health.reset()
    job_health.record_schedule("newsapi", 12 * 3600)
    job_health.record_success("newsapi", 2318)
    job_health.write_artifact(artifact)
    last_run = datetime.fromisoformat(job_health.snapshot()["jobs"]["newsapi"]["last_run"])
    job_health.reset()
    due = last_run + timedelta(hours=12)
    # The daily prices slot is staggered against the interval jobs like any other first run,
    # so one falling in the STARTUP_STAGGER_SECONDS before `due` would push `newsapi` behind
    # it. With the default 18:00 New York slot that is every run started around 11:00 UTC in
    # winter -- the nightly's own time from the November DST change on. Hold it half a day off.
    prices_at = (due + timedelta(hours=12)).astimezone(scheduler.DAILY_JOB_TIMEZONE)

    sched = scheduler.build_scheduler(
        settings=_settings(
            scheduler_health_file=str(artifact), poll_prices_at=prices_at.strftime("%H:%M")
        )
    )
    newsapi = {job.id: job for job in sched.get_jobs()}["newsapi_poll"]

    assert newsapi.next_run_time == due


def test_a_job_the_restart_made_overdue_catches_up_shortly_after_start():
    job_health.reset()
    job_health.record_schedule("newsapi", 12 * 3600)
    job_health.record_success("newsapi", 1)
    now = datetime.now(UTC) + timedelta(hours=30)

    first = scheduler._first_run("newsapi", now=now)

    assert first == now + timedelta(seconds=scheduler.CATCH_UP_DELAY_SECONDS)


def test_a_start_now_job_fires_at_once_whatever_its_record_says():
    job_health.reset()
    job_health.record_schedule("prices", 24 * 3600)
    job_health.record_success("prices", 1)
    now = datetime.now(UTC)

    assert scheduler._first_run("prices", start_now=True, now=now) == now


def test_first_run_without_a_record_still_waits_out_the_catch_up_delay():
    job_health.reset()
    now = datetime.now(UTC)

    first = scheduler._first_run("unknown", now=now)

    assert first == now + timedelta(seconds=scheduler.CATCH_UP_DELAY_SECONDS)


def test_stagger_spaces_runs_apart_in_input_order_and_never_earlier():
    now = datetime(2026, 10, 9, 19, 30, tzinfo=UTC)
    gap = timedelta(seconds=180)
    runs = [now + timedelta(minutes=5), now, now, now + timedelta(hours=12)]

    staggered = scheduler._stagger(runs, spacing=180)

    # The two start-now runs keep registration order; the catch-up queues behind them.
    assert staggered == [now + 2 * gap, now, now + gap, now + timedelta(hours=12)]
    assert all(after >= before for before, after in zip(runs, staggered, strict=True))


def test_stagger_leaves_runs_already_far_enough_apart_alone():
    now = datetime(2026, 10, 9, tzinfo=UTC)
    runs = [now, now + timedelta(minutes=10), now + timedelta(hours=1)]

    assert scheduler._stagger(runs, spacing=180) == runs
    assert scheduler._stagger([], spacing=180) == []


def test_add_staggered_adds_each_queued_job_on_its_staggered_first_run():
    from apscheduler.schedulers.blocking import BlockingScheduler

    now = datetime.now(UTC) + timedelta(hours=1)
    sched = BlockingScheduler(timezone="UTC")
    pending = [(lambda: None, "a", 60.0, now), (lambda: None, "b", 3600.0, now)]

    scheduler._add_staggered(sched, pending)

    jobs = {job.id: job for job in sched.get_jobs()}
    assert jobs["a"].next_run_time == now
    assert jobs["b"].next_run_time == now + timedelta(seconds=scheduler.STARTUP_STAGGER_SECONDS)
    assert jobs["b"].trigger.interval == timedelta(hours=1)


def test_no_two_jobs_first_fire_together_after_a_boot(monkeypatch):
    """2026-10-09: every Docker VM boot fired prices, index membership, the Finnhub backfill and
    both IPO polls in the same second; `serve` reached 1.65 GiB within minutes and, uncapped,
    ran the shared 4 GB VM out of memory. The startup jobs now come up one at a time."""
    job_health.reset()
    monkeypatch.setattr(scheduler, "_daily_catch_up_due", lambda label, at, **kw: True)
    before = datetime.now(UTC)
    sched = scheduler.build_scheduler(settings=_settings())
    jobs = sched.get_jobs()

    first_runs = sorted(job.next_run_time for job in jobs)
    gap = timedelta(seconds=scheduler.STARTUP_STAGGER_SECONDS)
    for earlier, later in zip(first_runs, first_runs[1:], strict=False):
        assert later - earlier >= gap
    # Staggered, still on startup: each start_now job fires within the window.
    window = before + len(jobs) * gap
    for job_id in ("finnhub_backfill", "prices_poll_catch_up", "index_membership_poll"):
        assert {j.id: j for j in jobs}[job_id].next_run_time <= window


def test_a_run_missed_while_the_host_slept_still_fires_once_on_wake():
    """APScheduler's default one-second grace would skip it and wait a whole interval more."""
    sched = scheduler.build_scheduler(settings=_settings())
    for job in sched.get_jobs():
        assert job.misfire_grace_time is None, job.id
        assert job.coalesce is True, job.id


def test_backfill_job_also_fires_on_startup():
    """Interval jobs normally first fire one interval after start; waiting a day would let
    free-tier history roll off, so the backfill job carries an immediate next_run_time."""
    sched = scheduler.build_scheduler(settings=_settings())
    jobs = {job.id: job for job in sched.get_jobs()}
    assert jobs["finnhub_backfill"].next_run_time is not None


def test_newsapi_is_actually_scheduled():
    """It was implemented, tested and reachable only by hand — so it never ran. Regression."""
    sched = scheduler.build_scheduler(settings=_settings())
    assert "newsapi_poll" in {job.id for job in sched.get_jobs()}


def test_build_scheduler_declares_each_job_cadence_for_staleness_checks():
    job_health.reset()
    scheduler.build_scheduler(settings=_settings())

    recorded = job_health.snapshot()["jobs"]
    assert recorded["prices"]["interval_seconds"] == 24 * 3600
    assert recorded["social"]["interval_seconds"] == 30 * 60
    assert recorded["newsapi"]["interval_seconds"] == 12 * 3600


def test_build_scheduler_restores_history_from_a_previous_run(tmp_path):
    """A `serve` restart must not blank the record of what each job last did."""
    artifact = tmp_path / "health.json"
    job_health.reset()
    job_health.record_success("prices", 6207)
    job_health.write_artifact(artifact)
    job_health.reset()

    scheduler.build_scheduler(settings=_settings(scheduler_health_file=str(artifact)))

    entry = job_health.snapshot()["jobs"]["prices"]
    assert entry["last_success"] is not None
    assert entry["last_wrote"] is not None
    assert entry["interval_seconds"] == 24 * 3600  # and the current cadence still wins


def test_build_scheduler_drops_a_job_it_no_longer_registers(tmp_path):
    """`reddit` became `social` when PRAW was retired. Seeded from the old artifact and never
    run again, the `reddit` entry would read stale forever and hold `health` red."""
    artifact = tmp_path / "health.json"
    job_health.reset()
    job_health.record_schedule("reddit", 30 * 60)
    job_health.record_failure("reddit", RuntimeError("REDDIT_CLIENT_ID/SECRET not set"))
    job_health.record_success("prices", 1)
    job_health.write_artifact(artifact)
    job_health.reset()

    scheduler.build_scheduler(settings=_settings(scheduler_health_file=str(artifact)))

    assert "reddit" not in job_health.snapshot()["jobs"]
    assert "reddit" not in job_health.load_artifact(artifact)["jobs"]
    assert job_health.snapshot()["jobs"]["prices"]["last_success"] is not None


def test_gateway_watch_fires_on_startup_on_its_own_cadence():
    """A login waiting for approval should reach the owner minutes after `serve` starts."""
    sched = scheduler.build_scheduler(settings=_settings(gateway_check_minutes=7))
    job = {j.id: j for j in sched.get_jobs()}["gateway_watch"]
    assert job.trigger.interval == timedelta(minutes=7)
    assert job.next_run_time is not None
    assert job_health.snapshot()["jobs"]["gateway"]["interval_seconds"] == 7 * 60


def test_gateway_watch_switched_off_is_a_recorded_skip():
    job = scheduler.gateway_watch_job(_settings(gateway_watch_enabled=False))
    assert job() == scheduler.GATEWAY_WATCH_OFF


def test_gateway_watch_is_off_by_default():
    """Nothing in `serve` trades yet, so the gateway container is left stopped to spare the
    shared Docker VM; a watch left on against it would hold `health` red every five minutes."""
    from ibkr_trader.config import Settings

    assert Settings.model_fields["gateway_watch_enabled"].default is False


def test_a_switched_off_gateway_watch_reads_healthy(tmp_path):
    artifact = tmp_path / "health.json"
    job_health.reset()
    job_health.record_schedule("gateway", 5 * 60)
    scheduler._guard(
        scheduler.gateway_watch_job(_settings(gateway_watch_enabled=False)),
        "gateway",
        artifact_path=str(artifact),
    )()

    entry = job_health.load_artifact(artifact)["jobs"]["gateway"]
    assert job_health.status_for(entry) == "ok"
    assert entry["last_result"] == scheduler.GATEWAY_WATCH_OFF


def test_gateway_watch_switched_on_is_the_settings_wired_watch(monkeypatch):
    from ibkr_trader import gateway_watch

    sentinel = object()
    seen = []
    monkeypatch.setattr(
        gateway_watch, "watch_from_settings", lambda settings: seen.append(settings) or sentinel
    )
    settings = _settings(gateway_watch_enabled=True)
    assert scheduler.gateway_watch_job(settings) is sentinel
    assert seen == [settings]


def test_ipo_polls_fire_on_startup_and_the_alert_runs_hourly():
    job_health.reset()
    before = datetime.now(UTC)
    sched = scheduler.build_scheduler(settings=_settings(poll_ipo_hours=4))
    jobs = {j.id: j for j in sched.get_jobs()}
    startup_window = len(jobs) * timedelta(seconds=scheduler.STARTUP_STAGGER_SECONDS)
    for job_id in ("ipo_calendar_poll", "ipo_filings_poll"):
        assert jobs[job_id].trigger.interval == timedelta(hours=4)
        assert jobs[job_id].next_run_time <= before + startup_window
    assert jobs["ipo_alerts"].trigger.interval == timedelta(hours=1)
    assert jobs["ipo_alerts"].next_run_time >= before + timedelta(hours=1)
    recorded = job_health.snapshot()["jobs"]
    assert recorded["ipo_filings"]["interval_seconds"] == 4 * 3600
    assert recorded["ipo_alerts"]["interval_seconds"] == 3600


def test_ipo_alert_job_calls_ipo_watch_with_the_settings(monkeypatch):
    from ibkr_trader import ipo_watch

    seen = []
    monkeypatch.setattr(ipo_watch, "alert_job", lambda settings: seen.append(settings) or 7)
    settings = _settings()
    sched = scheduler.build_scheduler(settings=settings)
    job = {j.id: j for j in sched.get_jobs()}["ipo_alerts"]
    job_health.reset()
    job.func()
    assert seen == [settings]
    assert job_health.snapshot()["jobs"]["ipo_alerts"]["last_result"] == "7"


def test_poll_ipo_calendar_runs_the_finnhub_connector(monkeypatch):
    from data_lake.ingestion.market import finnhub_ipo

    monkeypatch.setattr(finnhub_ipo.FinnhubIpoCalendarConnector, "fetch", lambda self: 12)
    assert scheduler.poll_ipo_calendar() == 12


def test_poll_ipo_filings_failure_propagates_to_the_guard(monkeypatch):
    from data_lake.ingestion.market import sec_edgar

    def refuse(self):
        raise RuntimeError("SEC_USER_AGENT is not set")

    monkeypatch.setattr(sec_edgar.EdgarRegistrationConnector, "fetch", refuse)
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        scheduler.poll_ipo_filings()


def test_poll_ipo_filings_returns_the_connector_count(monkeypatch):
    from data_lake.ingestion.market import sec_edgar

    monkeypatch.setattr(sec_edgar.EdgarRegistrationConnector, "fetch", lambda self: 3)
    assert scheduler.poll_ipo_filings() == 3


def test_build_scheduler_honours_overridden_cadence():
    sched = scheduler.build_scheduler(settings=_settings(poll_social_minutes=5))
    job = {j.id: j for j in sched.get_jobs()}["social_poll"]
    assert job.trigger.interval == timedelta(minutes=5)


def test_poll_social_returns_connector_count(monkeypatch):
    from data_lake.ingestion.social.social_scraper import SocialScraperConnector

    monkeypatch.setattr(SocialScraperConnector, "fetch", lambda self, **kw: 12)
    assert scheduler.poll_social() == 12


def test_poll_social_lets_a_missing_export_fail_the_job(monkeypatch):
    """No export in the archive is the connector's error, not a 0 that reads as quiet."""
    from data_lake.ingestion.social import social_scraper

    def boom(self, **kwargs):
        raise social_scraper.SocialScraperDatasetMissing("no 'social_scraper_posts' manifest")

    monkeypatch.setattr(social_scraper.SocialScraperConnector, "fetch", boom)
    with pytest.raises(social_scraper.SocialScraperDatasetMissing):
        scheduler.poll_social()


def test_poll_social_job_skips_without_an_archive_backend(monkeypatch):
    """43 runs of `RuntimeError: REDDIT_CLIENT_ID/SECRET not set` kept `ibkr-trader health`
    red, and with it devkit's collector tray, over a source nobody had configured. Its
    replacement reads the archive, so with no backend it is a skip, like the archive jobs --
    said in the result."""
    from data_lake.ingestion.social.social_scraper import SocialScraperConnector

    monkeypatch.setattr(SocialScraperConnector, "fetch", lambda self, **kw: pytest.fail("fetched"))
    settings = SimpleNamespace(archive_backend="none")
    assert scheduler.poll_social_job(settings) == scheduler.SOCIAL_UNCONFIGURED
    # Registered bare, it reads the settings `configure_lake` hands the connector.
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    assert scheduler.poll_social_job() == scheduler.SOCIAL_UNCONFIGURED


@pytest.mark.parametrize("backend", ["local", "s3"])
def test_poll_social_job_polls_once_an_archive_is_configured(monkeypatch, backend):
    from data_lake.ingestion.social.social_scraper import SocialScraperConnector

    monkeypatch.setattr(SocialScraperConnector, "fetch", lambda self, **kw: 7)
    assert scheduler.poll_social_job(SimpleNamespace(archive_backend=backend)) == 7


def test_an_unconfigured_social_run_is_recorded_as_a_success_with_its_reason():
    job_health.reset()
    settings = SimpleNamespace(archive_backend="none")
    scheduler._guard(lambda: scheduler.poll_social_job(settings), "social", artifact_path="")()

    entry = job_health.snapshot()["jobs"]["social"]
    assert entry["consecutive_failures"] == 0
    assert entry["last_result"] == scheduler.SOCIAL_UNCONFIGURED
    assert entry["last_wrote"] is None


def test_poll_trends_noops_without_keywords():
    assert scheduler.poll_trends([]) == 0


def test_poll_trends_calls_connector_with_keywords(monkeypatch):
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    seen = {}

    def fake_fetch(self, keywords=None, **kw):
        seen["keywords"] = keywords
        return len(keywords)

    monkeypatch.setattr(GoogleTrendsConnector, "fetch", fake_fetch)
    assert scheduler.poll_trends(["AAPL", "Tesla"]) == 2
    assert seen["keywords"] == ["AAPL", "Tesla"]


def test_poll_trends_pairs_sends_one_request_per_keyword(monkeypatch):
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    calls: list[dict] = []

    def fake_fetch(self, keywords=None, geo="", timeframe="", skip_if_newer_than_days=0.0, **kw):
        calls.append(
            {
                "keywords": keywords,
                "geo": geo,
                "timeframe": timeframe,
                "skip_days": skip_if_newer_than_days,
            }
        )
        return 5

    monkeypatch.setattr(GoogleTrendsConnector, "fetch", fake_fetch)

    total = scheduler.poll_trends_pairs([("AAPL", "Apple"), ("NVDA", "Nvidia")], geo="CA")

    assert total == 10
    # one keyword per request so each series keeps its own 0-100 scale
    assert [c["keywords"] for c in calls] == [["Apple"], ["Nvidia"]]
    assert all(c["geo"] == "CA" for c in calls)
    assert all(c["timeframe"] == "today 5-y" for c in calls)  # backfill default
    assert all(c["skip_days"] == 14.0 for c in calls)  # freshness skip on by default


def test_poll_trends_pairs_skips_a_failing_keyword(monkeypatch):
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    def fake_fetch(self, keywords=None, **kw):
        if keywords == ["Nvidia"]:
            raise RuntimeError("429")
        return 3

    monkeypatch.setattr(GoogleTrendsConnector, "fetch", fake_fetch)
    pairs = [("AAPL", "Apple"), ("NVDA", "Nvidia"), ("TSLA", "Tesla")]
    assert scheduler.poll_trends_pairs(pairs) == 6  # Apple + Tesla, Nvidia swallowed


def test_poll_trends_mapping_missing_file_is_noop(tmp_path):
    assert scheduler.poll_trends_mapping(str(tmp_path / "nope.txt")) == 0


def test_poll_trends_job_prefers_mapping_file(monkeypatch, tmp_path):
    mapping = tmp_path / "m.txt"
    mapping.write_text("AAPL,Apple\n", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(
        scheduler, "poll_trends_mapping", lambda path, **kw: seen.setdefault("path", path) and 7
    )
    settings = _settings(trends_mapping_file=str(mapping), trends_keywords=["ignored"])
    scheduler.poll_trends_job(settings)
    assert seen["path"] == str(mapping)


def test_poll_trends_job_falls_back_to_keywords(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(
        scheduler, "poll_trends", lambda keywords: seen.setdefault("keywords", keywords) and 0
    )
    settings = _settings(
        trends_mapping_file=str(tmp_path / "absent.txt"), trends_keywords=["Tesla"]
    )
    scheduler.poll_trends_job(settings)
    assert seen["keywords"] == ["Tesla"]


def _patch_newsapi(monkeypatch, fake_fetch, fresh: set[str] | None = None):
    from data_lake.ingestion.news import newsapi

    monkeypatch.setattr(newsapi.NewsApiConnector, "fetch", fake_fetch)
    monkeypatch.setattr(newsapi, "fresh_tagged_symbols", lambda cutoff: fresh or set())


def test_poll_newsapi_pairs_skips_fresh_symbols(monkeypatch):
    calls: list[dict] = []

    def fake_fetch(self, query="", symbol="", **kw):
        calls.append({"query": query, "symbol": symbol})
        return 4

    _patch_newsapi(monkeypatch, fake_fetch, fresh={"AAPL"})

    total = scheduler.poll_newsapi_pairs([("AAPL", "Apple Inc"), ("NVDA", "Nvidia")])

    assert total == 4
    assert calls == [{"query": "Nvidia", "symbol": "NVDA"}]  # AAPL fresh — no request spent


def test_poll_newsapi_pairs_respects_request_budget(monkeypatch):
    calls: list[str] = []

    def fake_fetch(self, query="", symbol="", **kw):
        calls.append(symbol)
        return 1

    _patch_newsapi(monkeypatch, fake_fetch)

    total = scheduler.poll_newsapi_pairs([("A", "a"), ("B", "b"), ("C", "c")], max_requests=2)

    assert calls == ["A", "B"]  # budget stops the run; C stays stale for the next run
    assert total == 2


def test_poll_newsapi_pairs_aborts_on_fatal_status(monkeypatch):
    from data_lake.ingestion.news.newsapi import NewsApiProviderError

    calls: list[str] = []

    def fake_fetch(self, query="", symbol="", **kw):
        calls.append(symbol)
        if symbol == "B":
            raise NewsApiProviderError("quota gone", status_code=429)
        return 1

    _patch_newsapi(monkeypatch, fake_fetch)

    total = scheduler.poll_newsapi_pairs([("A", "a"), ("B", "b"), ("C", "c")])

    assert calls == ["A", "B"]  # C not attempted — every further call would 429 too
    assert total == 1


def test_poll_newsapi_pairs_skips_a_failing_query(monkeypatch):
    from data_lake.ingestion.news.newsapi import NewsApiProviderError

    def fake_fetch(self, query="", symbol="", **kw):
        if symbol == "B":
            raise NewsApiProviderError("400 bad query", status_code=400)
        return 1

    _patch_newsapi(monkeypatch, fake_fetch)
    # non-fatal per-query failure is swallowed; the rest of the list still runs
    assert scheduler.poll_newsapi_pairs([("A", "a"), ("B", "b"), ("C", "c")]) == 2


def test_poll_newsapi_pairs_zero_refresh_disables_freshness_check(monkeypatch):
    from data_lake.ingestion.news import newsapi

    def boom(cutoff):
        raise AssertionError("freshness check must not run when refresh_after_hours=0")

    monkeypatch.setattr(newsapi.NewsApiConnector, "fetch", lambda self, **kw: 1)
    monkeypatch.setattr(newsapi, "fresh_tagged_symbols", boom)

    assert scheduler.poll_newsapi_pairs([("A", "a")], refresh_after_hours=0) == 1


def test_poll_finnhub_news_iterates_universe_and_spaces_calls(monkeypatch, tmp_path):
    universe = tmp_path / "u.txt"
    universe.write_text("aapl\nmsft\ngoog\n")
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    calls: list[str] = []
    sleeps: list[float] = []

    def fake_fetch(self, symbol="", **kw):
        calls.append(symbol)
        return 2

    monkeypatch.setattr(FinnhubNewsConnector, "fetch", fake_fetch)

    total = scheduler.poll_finnhub_news(
        str(universe), request_spacing_seconds=1.1, sleep=sleeps.append
    )

    assert total == 6  # 3 symbols * 2 articles each
    assert calls == ["AAPL", "MSFT", "GOOG"]
    assert sleeps == [1.1, 1.1]  # spaced between calls, not before the first


def test_poll_finnhub_news_passes_backfill_window_through(monkeypatch, tmp_path):
    universe = tmp_path / "u.txt"
    universe.write_text("aapl\n")
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    seen = {}

    def fake_fetch(self, symbol="", date_from="", date_to="", **kw):
        seen.update(date_from=date_from, date_to=date_to)
        return 1

    monkeypatch.setattr(FinnhubNewsConnector, "fetch", fake_fetch)

    scheduler.poll_finnhub_news(
        str(universe), 0.0, sleep=lambda _s: None, date_from="2025-07-16", date_to="2026-07-15"
    )
    assert seen == {"date_from": "2025-07-16", "date_to": "2026-07-15"}


def test_poll_finnhub_news_skips_a_failing_symbol(monkeypatch, tmp_path):
    universe = tmp_path / "u.txt"
    universe.write_text("aapl\nbad\nmsft\n")
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    def fake_fetch(self, symbol="", **kw):
        if symbol == "BAD":
            raise RuntimeError("provider blew up")
        return 1

    monkeypatch.setattr(FinnhubNewsConnector, "fetch", fake_fetch)

    total = scheduler.poll_finnhub_news(str(universe), 0.0, sleep=lambda _s: None)
    assert total == 2  # AAPL + MSFT, BAD swallowed


# --- a swallowed error for EVERY item must still fail the job ---------------------------
# The actual cause of two weeks of stale Finnhub news: the database was unreachable, all 190
# symbols failed their write, and the poll reported "upserted 0 articles across 190 symbols".


def test_poll_finnhub_news_fails_when_every_symbol_failed(monkeypatch, tmp_path):
    universe = tmp_path / "u.txt"
    universe.write_text("aapl\nmsft\ngoog\n")
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    def dead_db(self, symbol="", **kw):
        raise _operational_error()

    monkeypatch.setattr(FinnhubNewsConnector, "fetch", dead_db)

    with pytest.raises(OperationalError):  # the type survives, so _guard still retries it
        scheduler.poll_finnhub_news(str(universe), 0.0, sleep=lambda _s: None)


def test_poll_finnhub_news_still_tolerates_a_partial_failure(monkeypatch, tmp_path):
    """One dead ticker must stay a skip — that is what the per-symbol catch is for."""
    universe = tmp_path / "u.txt"
    universe.write_text("aapl\nbad\nmsft\n")
    from data_lake.ingestion.news.finnhub_news import FinnhubNewsConnector

    def fake_fetch(self, symbol="", **kw):
        if symbol == "BAD":
            raise RuntimeError("provider blew up")
        return 1

    monkeypatch.setattr(FinnhubNewsConnector, "fetch", fake_fetch)
    assert scheduler.poll_finnhub_news(str(universe), 0.0, sleep=lambda _s: None) == 2


def test_poll_finnhub_news_empty_universe_does_not_fail():
    """Zero symbols is not "everything failed"; it is nothing to do."""
    assert scheduler.poll_finnhub_news("", 0.0, sleep=lambda _s: None) == 0


def test_poll_yahoo_prices_fails_when_every_symbol_failed(monkeypatch):
    from data_lake.ingestion.market.yahoo import YahooConnector

    scope = _sqlite_session_scope()
    monkeypatch.setattr(scheduler, "get_session", scope)
    monkeypatch.setattr(
        "data_lake.ingestion.market.yahoo_common.tracked_yahoo_symbols",
        lambda session: ["AAPL", "MSFT"],
    )

    def dead_db(self, symbol="", **kwargs):
        raise _operational_error()

    monkeypatch.setattr(YahooConnector, "fetch", dead_db)

    with pytest.raises(OperationalError):
        scheduler.poll_yahoo_prices()


def test_poll_trends_pairs_fails_when_every_keyword_failed(monkeypatch):
    from data_lake.ingestion.social.google_trends import GoogleTrendsConnector

    def dead_db(self, keywords=None, **kw):
        raise _operational_error()

    monkeypatch.setattr(GoogleTrendsConnector, "fetch", dead_db)

    with pytest.raises(OperationalError):
        scheduler.poll_trends_pairs([("AAPL", "Apple"), ("NVDA", "Nvidia")])


def test_poll_finnhub_news_missing_universe_is_noop(tmp_path):
    total = scheduler.poll_finnhub_news(str(tmp_path / "nope.txt"), 0.0, sleep=lambda _s: None)
    assert total == 0


def test_backfill_finnhub_news_reads_universe_and_delegates(monkeypatch, tmp_path):
    universe = tmp_path / "tickers.txt"
    universe.write_text("aapl\nMSFT\n")
    seen = {}

    def fake_run_backfill(symbols, **kwargs):
        seen["symbols"] = symbols
        seen["kwargs"] = kwargs
        return 7

    from data_lake.ingestion.news import finnhub_backfill

    monkeypatch.setattr(finnhub_backfill, "run_backfill", fake_run_backfill)

    count = scheduler.backfill_finnhub_news(
        str(universe),
        backfill_days=365,
        chunk_days=30,
        max_requests=2000,
        request_spacing_seconds=1.1,
    )
    assert count == 7
    assert seen["symbols"] == ["AAPL", "MSFT"]
    assert seen["kwargs"]["backfill_days"] == 365
    assert seen["kwargs"]["max_requests"] == 2000


def test_backfill_finnhub_news_missing_universe_is_noop(tmp_path):
    assert (
        scheduler.backfill_finnhub_news(
            str(tmp_path / "absent.txt"),
            backfill_days=365,
            chunk_days=30,
            max_requests=2000,
            request_spacing_seconds=1.1,
        )
        == 0
    )


def _sqlite_session_scope():
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from ibkr_trader.db.models import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    return scope


def test_poll_yahoo_prices_refreshes_each_tracked_symbol(monkeypatch):
    from datetime import UTC, datetime

    from data_lake.ingestion.market.yahoo import YahooConnector

    from ibkr_trader.db.models import Instrument, PriceBar

    scope = _sqlite_session_scope()
    with scope() as session:
        for symbol, exchange, currency in (("XEQT", "TSX", "CAD"), ("AAPL", "SMART", "USD")):
            instrument = Instrument(symbol=symbol, exchange=exchange, currency=currency)
            session.add(instrument)
            session.flush()
            session.add(
                PriceBar(
                    instrument_id=instrument.id,
                    ts=datetime(2026, 7, 7, tzinfo=UTC),
                    bar_size="1 day",
                    source="yahoo",
                    what_to_show="ADJUSTED_LAST",
                    open=1.0,
                    high=1.0,
                    low=1.0,
                    close=1.0,
                    volume=1.0,
                )
            )

    fetched: list[str] = []

    def fake_fetch(self, symbol="", **kwargs):
        fetched.append(symbol)
        if symbol == "AAPL":
            raise RuntimeError("yahoo hiccup")  # must be skipped, not fatal
        return 3

    monkeypatch.setattr(scheduler, "get_session", scope)
    monkeypatch.setattr(YahooConnector, "fetch", fake_fetch)

    assert scheduler.poll_yahoo_prices() == 3
    assert fetched == ["AAPL", "XEQT.TO"]


def test_poll_fx_starts_from_newest_stored_bar(monkeypatch):
    from datetime import UTC, datetime

    from data_lake.ingestion.market.fmp_fx import FmpFxConnector
    from data_lake.ingestion.market.yahoo_fx import YahooFxConnector

    from ibkr_trader.db.models import Instrument, PriceBar

    scope = _sqlite_session_scope()
    with scope() as session:
        instrument = Instrument(symbol="USDCAD", exchange="IDEALPRO", currency="CAD")
        session.add(instrument)
        session.flush()
        session.add(
            PriceBar(
                instrument_id=instrument.id,
                ts=datetime(2026, 7, 7, tzinfo=UTC),
                bar_size="1 day",
                source="fmp",
                what_to_show="TRADES",
                open=1.3,
                high=1.3,
                low=1.3,
                close=1.3,
                volume=None,
            )
        )

    seen = {}
    yahoo_pairs = []

    def fake_fmp_fetch(self, pair="", date_from="", **kwargs):
        seen[pair] = date_from
        return 5

    def fake_yahoo_fetch(self, pair="", **kwargs):
        yahoo_pairs.append(pair)
        return 2

    monkeypatch.setattr(scheduler, "get_session", scope)
    monkeypatch.setattr(FmpFxConnector, "fetch", fake_fmp_fetch)
    monkeypatch.setattr(YahooFxConnector, "fetch", fake_yahoo_fetch)

    assert scheduler.poll_fx(["USDCAD"]) == 7  # both providers refreshed per pair
    assert seen == {"USDCAD": "2026-07-04"}  # newest bar minus the 3-day overlap
    assert yahoo_pairs == ["USDCAD"]  # yahoo does its own incremental bookkeeping


def test_newest_fx_bar_answers_from_the_recent_window_before_the_whole_history():
    """An unbounded ``max(ts)`` plans over all ~790 ``price_bars`` chunks; a pair polled on
    schedule has a bar inside the window, so one bounded query answers it."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import event

    from ibkr_trader.db.models import Instrument, PriceBar

    now = datetime(2026, 10, 11, tzinfo=UTC)
    scope = _sqlite_session_scope()
    with scope() as session:
        instrument = Instrument(symbol="USDCAD", exchange="IDEALPRO", currency="CAD")
        session.add(instrument)
        session.flush()
        for age in (2, 400):
            session.add(
                PriceBar(
                    instrument_id=instrument.id,
                    ts=now - timedelta(days=age),
                    bar_size="1 day",
                    source="fmp",
                    what_to_show="TRADES",
                    open=1.3,
                    high=1.3,
                    low=1.3,
                    close=1.3,
                    volume=None,
                )
            )

    with scope() as session:
        selects: list[str] = []
        event.listen(
            session.get_bind(),
            "before_cursor_execute",
            lambda conn, cursor, statement, *args: selects.append(statement),
        )
        newest = scheduler._newest_fx_bar(session, "USDCAD", now=now)
        assert newest is not None
        assert newest.date() == (now - timedelta(days=2)).date()
        assert len(selects) == 1
        assert "price_bars.ts >=" in selects[0]

        stale = scheduler._newest_fx_bar(session, "USDCAD", now=now + timedelta(days=300))
        assert stale is not None
        assert stale.date() == (now - timedelta(days=2)).date()
        assert len(selects) == 3  # the bounded miss, then the whole history

        assert scheduler._newest_fx_bar(session, "EURCAD", now=now) is None


def test_poll_fx_empty_history_fetches_full_range(monkeypatch):
    from data_lake.ingestion.market.fmp_fx import FmpFxConnector
    from data_lake.ingestion.market.yahoo_fx import YahooFxConnector

    scope = _sqlite_session_scope()
    seen = {}

    def fake_fetch(self, pair="", date_from="", **kwargs):
        seen[pair] = date_from
        return 9

    monkeypatch.setattr(scheduler, "get_session", scope)
    monkeypatch.setattr(FmpFxConnector, "fetch", fake_fetch)
    monkeypatch.setattr(YahooFxConnector, "fetch", lambda self, pair="", **kwargs: 0)

    assert scheduler.poll_fx(["EURCAD"]) == 9
    assert seen == {"EURCAD": ""}  # no stored bars -> connector default (full history)


def test_poll_fx_provider_failures_are_isolated(monkeypatch):
    """One provider blowing up must not stop the other (or the pair loop)."""
    from data_lake.ingestion.market.fmp_fx import FmpFxConnector
    from data_lake.ingestion.market.yahoo_fx import YahooFxConnector

    scope = _sqlite_session_scope()

    def broken_fmp(self, pair="", date_from="", **kwargs):
        raise RuntimeError("fmp down")

    monkeypatch.setattr(scheduler, "get_session", scope)
    monkeypatch.setattr(FmpFxConnector, "fetch", broken_fmp)
    monkeypatch.setattr(YahooFxConnector, "fetch", lambda self, pair="", **kwargs: 4)

    assert scheduler.poll_fx(["USDCAD"]) == 4  # yahoo still contributed


def test_run_sentiment_scoring_uses_a_session(monkeypatch):
    from contextlib import contextmanager

    from ibkr_trader.signals import sentiment

    class FakeSession:
        pass

    @contextmanager
    def fake_get_session():
        yield FakeSession()

    monkeypatch.setattr(scheduler, "get_session", fake_get_session)
    monkeypatch.setattr(
        sentiment, "score_pending", lambda session: {"news_articles": 2, "social_posts": 1}
    )

    assert scheduler.run_sentiment_scoring() == {"news_articles": 2, "social_posts": 1}


def test_run_prune_uses_a_session(monkeypatch):
    from contextlib import contextmanager

    calls = {}

    class FakeSession:
        pass

    @contextmanager
    def fake_get_session():
        yield FakeSession()

    def fake_prune(session, *, min_age_days):
        calls["min_age_days"] = min_age_days
        return {"news_articles": 3, "social_posts": 4}

    monkeypatch.setattr(scheduler, "get_session", fake_get_session)
    monkeypatch.setattr(scheduler, "prune_scored_raw", fake_prune)

    result = scheduler.run_prune(min_age_days=2)
    assert result == {"news_articles": 3, "social_posts": 4}
    assert calls["min_age_days"] == 2


# --- cold-storage offload jobs ----------------------------------------------------------


@pytest.fixture
def fake_session(monkeypatch):
    """Hand the archive jobs a throwaway session without touching a database."""
    from contextlib import contextmanager

    session = object()

    @contextmanager
    def fake_get_session():
        yield session

    monkeypatch.setattr(scheduler, "get_session", fake_get_session)
    return session


def _archive_result(rows_archived: int, rows_removed: int):
    return SimpleNamespace(
        rows_archived=rows_archived,
        rows_removed=rows_removed,
        objects={"price_bars/bar_size=1_min/2020-01.parquet": rows_archived},
    )


@pytest.mark.parametrize(
    ("job", "target"),
    [
        (scheduler.run_archive_bars, "archive_price_bars"),
        (scheduler.run_archive_raw, "archive_raw_payloads"),
    ],
)
def test_archive_jobs_no_op_when_the_backend_is_off(monkeypatch, job, target):
    """A default install has no bucket; that must be a quiet skip, not a daily failure."""
    import data_lake.archive as lake_archive

    def fail(*args, **kwargs):
        raise AssertionError("must not reach the archive with the backend off")

    monkeypatch.setattr(lake_archive, "store_from_settings", fail)
    monkeypatch.setattr(lake_archive, target, fail)

    assert job(_settings(archive_backend="none")) == {}


def test_run_archive_bars_passes_the_configured_window(monkeypatch, fake_session):
    import data_lake.archive as lake_archive

    calls = {}
    store = object()

    def fake_archive(session, given_store, *, older_than_days):
        calls.update(session=session, store=given_store, older_than_days=older_than_days)
        return _archive_result(12, 12)

    monkeypatch.setattr(lake_archive, "store_from_settings", lambda: store)
    monkeypatch.setattr(lake_archive, "archive_price_bars", fake_archive)

    result = scheduler.run_archive_bars(
        _settings(archive_backend="local", archive_bars_older_than_days=90)
    )

    assert result == {"bars_archived": 12}
    assert calls["older_than_days"] == 90
    assert calls["session"] is fake_session
    assert calls["store"] is store


def test_run_archive_raw_passes_the_configured_grace(monkeypatch, fake_session):
    import data_lake.archive as lake_archive

    calls = {}

    def fake_archive(session, store, *, min_age_days):
        calls["min_age_days"] = min_age_days
        return _archive_result(7, 7)

    monkeypatch.setattr(lake_archive, "store_from_settings", lambda: object())
    monkeypatch.setattr(lake_archive, "archive_raw_payloads", fake_archive)

    result = scheduler.run_archive_raw(
        _settings(archive_backend="local", archive_raw_min_age_days=30)
    )

    assert result == {"payloads_archived": 7}
    assert calls["min_age_days"] == 30


def test_archive_job_counts_reach_the_health_registry(monkeypatch, fake_session):
    """The returned dict has to be shaped so ``_rows_written`` sees the offload as a write."""
    import data_lake.archive as lake_archive

    monkeypatch.setattr(lake_archive, "store_from_settings", lambda: object())
    monkeypatch.setattr(
        lake_archive,
        "archive_price_bars",
        lambda session, store, *, older_than_days: _archive_result(5, 5),
    )
    job_health.reset()
    settings = _settings(archive_backend="local")

    scheduler._guard(
        lambda: scheduler.run_archive_bars(settings), "archive_bars", artifact_path=""
    )()

    entry = job_health.snapshot()["jobs"]["archive_bars"]
    assert entry["last_wrote"] is not None
    assert entry["last_error"] is None


def test_archive_job_failure_is_recorded_not_raised(monkeypatch):
    """A bucket outage must not kill the scheduler, and must not vanish either."""
    import data_lake.archive as lake_archive

    def boom():
        raise RuntimeError("bucket unreachable")

    monkeypatch.setattr(lake_archive, "store_from_settings", boom)
    job_health.reset()
    settings = _settings(archive_backend="s3")

    scheduler._guard(lambda: scheduler.run_archive_raw(settings), "archive_raw", artifact_path="")()

    entry = job_health.snapshot()["jobs"]["archive_raw"]
    assert entry["consecutive_failures"] == 1
    assert "bucket unreachable" in entry["last_error"]


def test_guard_swallows_and_logs_exceptions():
    def boom():
        raise RuntimeError("nope")

    guarded = scheduler._guard(boom, "boom_job", artifact_path="")
    guarded()  # must not raise


def test_guard_runs_the_job():
    ran = {}
    scheduler._guard(lambda: ran.setdefault("x", 1), "ok", artifact_path="")()
    assert ran == {"x": 1}


# --- health recording -------------------------------------------------------------------
# The regression these cover: a guarded job that raises used to leave nothing behind except a
# log line that APScheduler immediately followed with "executed successfully".


def test_guard_records_a_success_with_its_result():
    job_health.reset()
    scheduler._guard(lambda: 809, "prices", artifact_path="")()

    entry = job_health.snapshot()["jobs"]["prices"]
    assert entry["last_success"] is not None
    assert entry["last_result"] == "809"


def test_guard_records_a_failure_with_its_error():
    job_health.reset()

    def boom():
        raise RuntimeError("db is gone")

    scheduler._guard(boom, "prices", artifact_path="")()

    entry = job_health.snapshot()["jobs"]["prices"]
    assert entry["consecutive_failures"] == 1
    assert entry["last_error"] == "RuntimeError: db is gone"
    assert entry["last_success"] is None


def test_guard_writes_the_health_artifact_after_a_failed_run(tmp_path):
    """The artifact has to be written on failure too, not only on success."""
    job_health.reset()
    artifact = tmp_path / "health.json"

    def boom():
        raise RuntimeError("db is gone")

    scheduler._guard(boom, "prices", artifact_path=str(artifact))()

    assert job_health.load_artifact(artifact)["jobs"]["prices"]["last_error"]


# --- transient-failure retry ------------------------------------------------------------


class _FakeScheduler:
    """Records add_job calls; enough surface for the retry path."""

    def __init__(self):
        self.jobs = []

    def add_job(self, func, trigger=None, **kwargs):
        self.jobs.append({"func": func, "trigger": trigger, **kwargs})


def _operational_error():
    from sqlalchemy.exc import OperationalError

    return OperationalError("SELECT 1", {}, Exception("could not translate host name 'db'"))


def test_guard_retries_a_database_failure_instead_of_waiting_a_full_interval():
    """The 24 h-gap bug: a startup job that met a booting database waited a whole day."""
    job_health.reset()
    fake = _FakeScheduler()

    def boom():
        raise _operational_error()

    scheduler._guard(boom, "prices", scheduler=fake, artifact_path="")()

    assert len(fake.jobs) == 1
    retry = fake.jobs[0]
    assert retry["trigger"] == "date"
    assert retry["id"] == "prices_retry"
    assert retry["replace_existing"] is True


def test_retry_delay_backs_off_with_each_consecutive_failure():
    job_health.reset()
    fake = _FakeScheduler()

    def boom():
        raise _operational_error()

    guarded = scheduler._guard(
        boom, "prices", scheduler=fake, retry_delays=(300, 900), artifact_path=""
    )
    guarded()
    guarded()

    gaps = [(job["run_date"] - datetime.now(UTC)).total_seconds() for job in fake.jobs]
    assert 280 < gaps[0] < 310  # ~5 min
    assert 880 < gaps[1] < 910  # ~15 min


def test_retries_stop_after_the_delay_list_is_exhausted():
    """Otherwise a permanently dead database would be retried forever."""
    job_health.reset()
    fake = _FakeScheduler()

    def boom():
        raise _operational_error()

    guarded = scheduler._guard(
        boom, "prices", scheduler=fake, retry_delays=(300,), artifact_path=""
    )
    guarded()
    guarded()
    guarded()

    assert len(fake.jobs) == 1  # only the first failure earned a retry


def test_a_non_transient_failure_is_not_retried():
    """A missing credential will not fix itself in five minutes; retrying is just noise."""
    job_health.reset()
    fake = _FakeScheduler()

    def boom():
        raise RuntimeError("REDDIT_CLIENT_ID/SECRET not set")

    scheduler._guard(boom, "reddit", scheduler=fake, artifact_path="")()

    assert fake.jobs == []


def test_a_successful_run_clears_the_streak_so_retries_start_over():
    job_health.reset()
    fake = _FakeScheduler()
    outcomes = [_operational_error(), None, _operational_error()]

    def flaky():
        result = outcomes.pop(0)
        if result is not None:
            raise result

    guarded = scheduler._guard(flaky, "prices", scheduler=fake, artifact_path="")
    guarded()
    guarded()
    guarded()

    gaps = [(job["run_date"] - datetime.now(UTC)).total_seconds() for job in fake.jobs]
    assert len(gaps) == 2
    assert 280 < gaps[1] < 310  # back to the first delay, not escalated


def test_guard_without_a_scheduler_still_records_the_failure():
    job_health.reset()

    def boom():
        raise _operational_error()

    scheduler._guard(boom, "prices", scheduler=None, artifact_path="")()  # must not raise
    assert job_health.snapshot()["jobs"]["prices"]["consecutive_failures"] == 1


# --- startup database wait --------------------------------------------------------------


def test_wait_for_database_returns_immediately_when_reachable(monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def ok_session():
        yield SimpleNamespace(execute=lambda _stmt: None)

    monkeypatch.setattr(scheduler, "get_session", ok_session)
    slept: list[float] = []

    assert scheduler.wait_for_database(60.0, sleep=slept.append) is True
    assert slept == []


def test_wait_for_database_retries_until_the_database_answers(monkeypatch):
    from contextlib import contextmanager

    attempts = {"n": 0}

    @contextmanager
    def flaky_session():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _operational_error()
        yield SimpleNamespace(execute=lambda _stmt: None)

    monkeypatch.setattr(scheduler, "get_session", flaky_session)
    slept: list[float] = []

    assert scheduler.wait_for_database(60.0, sleep=slept.append) is True
    assert attempts["n"] == 3
    assert slept == [1.0, 2.0]  # exponential backoff between probes


def test_wait_for_database_gives_up_at_the_timeout(monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def dead_session():
        raise _operational_error()
        yield  # pragma: no cover - unreachable, keeps this a generator

    clock = {"t": 0.0}

    def fake_now():
        return clock["t"]

    def fake_sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr(scheduler, "get_session", dead_session)

    assert scheduler.wait_for_database(10.0, sleep=fake_sleep, now=fake_now) is False


def test_prepare_database_without_migrate_only_waits():
    calls = []

    scheduler.prepare_database(
        30.0,
        migrate=False,
        wait=lambda seconds: calls.append(("wait", seconds)) or True,
        upgrade=lambda: calls.append("upgrade"),
    )

    assert calls == [("wait", 30.0)]


def test_prepare_database_migrates_once_the_database_answers():
    """The upgrade needs the database up, so it runs after the wait, never before."""
    calls = []

    scheduler.prepare_database(
        30.0,
        migrate=True,
        wait=lambda seconds: calls.append("wait") or True,
        upgrade=lambda: calls.append("upgrade"),
    )

    assert calls == ["wait", "upgrade"]


def test_prepare_database_lets_a_failed_migration_stop_serve():
    """Serving against a schema behind the models is the failure this exists to end, so a
    migration that fails exits `serve` (the container restarts) rather than being logged."""

    def broken_upgrade():
        raise RuntimeError("relation already exists")

    with pytest.raises(RuntimeError, match="relation already exists"):
        scheduler.prepare_database(1.0, migrate=True, wait=lambda _s: True, upgrade=broken_upgrade)


def test_prepare_database_still_tries_the_migration_after_a_failed_wait(caplog):
    """A wait that times out is logged, not fatal -- the migration is what decides."""
    calls = []

    with caplog.at_level(logging.ERROR, logger=scheduler.__name__):
        scheduler.prepare_database(
            1.0, migrate=True, wait=lambda _s: False, upgrade=lambda: calls.append("upgrade")
        )

    assert calls == ["upgrade"]
    assert "starting anyway" in caplog.text


def test_wait_for_database_never_raises(monkeypatch):
    """A surprising error here must not stop `serve` from starting — jobs retry anyway."""
    from contextlib import contextmanager

    @contextmanager
    def exploding_session():
        raise ValueError("something unexpected")
        yield  # pragma: no cover - unreachable, keeps this a generator

    monkeypatch.setattr(scheduler, "get_session", exploding_session)

    assert scheduler.wait_for_database(0.0, sleep=lambda _s: None) is False


# --- the newsapi job --------------------------------------------------------------------


def test_poll_newsapi_job_batches_the_mapping_file(monkeypatch, tmp_path):
    mapping = tmp_path / "news-keywords.txt"
    mapping.write_text("AAPL,Apple Inc\nNVDA,Nvidia\n", encoding="utf-8")
    seen = {}

    def fake_pairs(pairs, refresh_after_hours=0.0, max_requests=0):
        seen.update(pairs=pairs, refresh=refresh_after_hours, budget=max_requests)
        return 11

    monkeypatch.setattr(scheduler, "poll_newsapi_pairs", fake_pairs)
    settings = _settings(
        newsapi_mapping_file=str(mapping), newsapi_refresh_after_hours=8.0, newsapi_max_requests=50
    )

    assert scheduler.poll_newsapi_job(settings) == 11
    assert seen["pairs"] == [("AAPL", "Apple Inc"), ("NVDA", "Nvidia")]
    assert seen["refresh"] == 8.0
    assert seen["budget"] == 50


def test_poll_newsapi_job_missing_mapping_file_is_noop(tmp_path):
    settings = _settings(newsapi_mapping_file=str(tmp_path / "absent.txt"))
    assert scheduler.poll_newsapi_job(settings) == 0


def test_poll_newsapi_job_unset_mapping_file_is_noop():
    assert scheduler.poll_newsapi_job(_settings(newsapi_mapping_file="")) == 0


# --- point-in-time S&P 500 universe -----------------------------------------------------


def test_register_market_data_jobs_wires_bars_and_the_index_universe():
    seen = {}

    def record(job_id, label, job, *, seconds, start_now=False, at=""):
        seen[job_id] = (label, seconds, start_now, at)

    settings = _settings(poll_index_prices_minutes=30, poll_prices_at="18:30")
    scheduler._register_market_data_jobs(record, settings)
    assert seen == {
        "prices_poll": ("prices", 24 * 3600, True, "18:30"),
        "index_membership_poll": ("index_membership", 24 * 3600, True, ""),
        "index_prices_poll": ("index_prices", 30 * 60, False, ""),
        "listings_poll": ("listings", 24 * 3600, True, ""),
    }


def _new_listings(monkeypatch, track):
    from ibkr_trader import listings

    names = ("SHOP", "T.TO", "NOK")
    found = [listings.Listing(name, name, 1e8, None) for name in names]
    monkeypatch.setattr(listings, "find_new", lambda *, min_traded_cad: found)
    monkeypatch.setattr(listings, "track", track)


def test_poll_listings_adds_a_batch_and_says_how_many_are_left(monkeypatch):
    def track(listing, today):
        if listing.symbol == "SHOP":
            raise RuntimeError("Yahoo timed out")
        return 750

    _new_listings(monkeypatch, track)
    assert scheduler.poll_listings(_settings(listings_max_new=2)) == {
        "added": 1,
        "added_tsx": 1,
        "failed": 1,
        "left": 1,
    }


def test_poll_listings_fails_when_not_one_could_be_added(monkeypatch):
    def track(listing, today):
        raise RuntimeError("database down")

    _new_listings(monkeypatch, track)
    with pytest.raises(RuntimeError):
        scheduler.poll_listings(_settings())


def test_register_text_jobs_wires_the_text_pipeline_in_order():
    seen = {}

    def record(job_id, label, job, *, seconds, start_now=False, at=""):
        seen[job_id] = (label, seconds, start_now)

    settings = _settings(poll_social_minutes=5, score_sentiment_minutes=10)
    scheduler._register_text_jobs(record, settings)
    assert list(seen) == [
        "social_poll",
        "finnhub_news_poll",
        "newsapi_poll",
        "trends_poll",
        "prune_raw",
        "finnhub_backfill",
        "sentiment_score",
    ]
    assert seen["social_poll"] == ("social", 5 * 60, False)
    assert seen["sentiment_score"] == ("sentiment", 10 * 60, False)
    assert seen["finnhub_backfill"][2] is True


def test_prices_poll_runs_daily_after_the_us_close_not_on_the_process_clock():
    """2026-10-08 and 2026-10-12: `prices` ran every 24 h from whenever `serve` started, which
    fell inside US trading hours, so each day's newest bar was a mid-session snapshot (CBOE's
    close sat below its low; 617 of 620 bars on 10-12 changed once re-fetched). It now fires at
    a New York wall-clock time after the 16:00 close, DST included."""
    job_health.reset()
    sched = scheduler.build_scheduler(settings=_settings(poll_prices_at="18:00"))
    job = {j.id: j for j in sched.get_jobs()}["prices_poll"]

    summer = job.trigger.get_next_fire_time(None, datetime(2026, 10, 13, 15, 0, tzinfo=UTC))
    winter = job.trigger.get_next_fire_time(None, datetime(2026, 11, 2, 15, 0, tzinfo=UTC))
    assert summer.astimezone(UTC) == datetime(2026, 10, 13, 22, 0, tzinfo=UTC)  # 18:00 EDT
    assert winter.astimezone(UTC) == datetime(2026, 11, 2, 23, 0, tzinfo=UTC)  # 18:00 EST
    # Every day, weekends too: a weekday-only slot leaves Friday→Monday at 72 h, past the
    # 2.5 x 24 h that `health` reads as stale.
    sunday = job.trigger.get_next_fire_time(None, datetime(2026, 10, 18, 12, 0, tzinfo=UTC))
    assert sunday.astimezone(UTC) == datetime(2026, 10, 18, 22, 0, tzinfo=UTC)
    assert job.misfire_grace_time is None and job.coalesce is True
    assert job_health.snapshot()["jobs"]["prices"]["interval_seconds"] == 24 * 3600


@pytest.mark.parametrize(
    ("now", "previous"),
    [
        # after today's slot → today's
        (datetime(2026, 10, 13, 23, 0, tzinfo=UTC), datetime(2026, 10, 13, 22, 0, tzinfo=UTC)),
        # before today's slot → yesterday's
        (datetime(2026, 10, 13, 15, 0, tzinfo=UTC), datetime(2026, 10, 12, 22, 0, tzinfo=UTC)),
        # the morning after DST ends: yesterday's slot was already on EST
        (datetime(2026, 11, 2, 12, 0, tzinfo=UTC), datetime(2026, 11, 1, 23, 0, tzinfo=UTC)),
    ],
)
def test_previous_daily_slot_is_on_the_new_york_wall_clock(now, previous):
    assert scheduler._previous_daily_slot("18:00", now=now) == previous


@pytest.mark.parametrize("at", ["", "18", "24:00", "18:60", "6pm", "-1:00"])
def test_a_bad_daily_time_is_refused_naming_the_setting(at):
    with pytest.raises(ValueError, match="POLL_PRICES_AT"):
        scheduler._parse_daily_at(at)


def _record_prices_success(monkeypatch, at: datetime) -> None:
    job_health.reset()
    with monkeypatch.context() as patch:
        patch.setattr(job_health, "_now", at.isoformat)
        job_health.record_success("prices", 1)


def test_daily_catch_up_runs_when_it_never_ran():
    job_health.reset()
    now = datetime(2026, 10, 13, 15, 0, tzinfo=UTC)  # 11:00 EDT, slot seven hours away
    assert scheduler._daily_catch_up_due("prices", "18:00", now=now) is True


def test_daily_catch_up_runs_when_the_last_slot_passed_without_a_success(monkeypatch):
    """The host was off over yesterday's 18:00: bars are a day behind until tonight."""
    _record_prices_success(monkeypatch, datetime(2026, 10, 11, 22, 5, tzinfo=UTC))
    now = datetime(2026, 10, 13, 15, 0, tzinfo=UTC)
    assert scheduler._daily_catch_up_due("prices", "18:00", now=now) is True


def test_a_restart_after_a_kept_slot_does_not_catch_up(monkeypatch):
    """The usual restart (a rebuild at 11:00): last night's run happened, so nothing is owed,
    and a run now would only store today's unfinished session."""
    _record_prices_success(monkeypatch, datetime(2026, 10, 12, 22, 5, tzinfo=UTC))
    now = datetime(2026, 10, 13, 15, 0, tzinfo=UTC)
    assert scheduler._daily_catch_up_due("prices", "18:00", now=now) is False


def test_daily_catch_up_leaves_it_to_a_slot_that_is_close():
    """Two runs of one label must not overlap; the slot is near enough to do the work."""
    job_health.reset()
    now = datetime(2026, 10, 13, 21, 0, tzinfo=UTC)  # 17:00 EDT, slot in an hour
    assert scheduler._daily_catch_up_due("prices", "18:00", now=now) is False


@pytest.mark.parametrize("due", [True, False])
def test_build_scheduler_adds_the_prices_catch_up_only_when_due(monkeypatch, due):
    job_health.reset()
    monkeypatch.setattr(scheduler, "_daily_catch_up_due", lambda label, at, **kw: due)
    before = datetime.now(UTC)
    jobs = {j.id: j for j in scheduler.build_scheduler(settings=_settings()).get_jobs()}

    assert ("prices_poll_catch_up" in jobs) is due
    if due:
        catch_up = jobs["prices_poll_catch_up"]
        assert catch_up.next_run_time <= before + timedelta(hours=1)  # on startup, staggered
        assert catch_up.trigger.get_next_fire_time(catch_up.next_run_time, before) is None


def test_poll_index_membership_runs_the_membership_connector(monkeypatch):
    from data_lake.ingestion.market.index_membership import Sp500MembershipConnector

    monkeypatch.setattr(Sp500MembershipConnector, "fetch", lambda self, **kw: 866)
    assert scheduler.poll_index_membership() == 866


def test_poll_index_membership_failure_propagates_to_the_guard(monkeypatch):
    from data_lake.ingestion.market.index_membership import Sp500MembershipConnector

    def refuse(self, **kw):
        raise ValueError("only 12 current members parsed; refusing to wipe the table")

    monkeypatch.setattr(Sp500MembershipConnector, "fetch", refuse)
    with pytest.raises(ValueError, match="refusing"):
        scheduler.poll_index_membership()


def _fake_report(**counts):
    base = dict(already=0, resolved_yahoo=0, resolved_tiingo=0, unpriced=0, deferred=0, failed={})
    base.update(counts)
    return SimpleNamespace(**base)


def test_poll_index_prices_without_a_tiingo_key_prices_from_yahoo_only(monkeypatch):
    seen = {}

    def fake_resolve(**kwargs):
        seen.update(kwargs)
        return _fake_report(resolved_yahoo=3, unpriced=2)

    monkeypatch.setattr(
        "data_lake.ingestion.market.index_pricing.resolve_index_prices", fake_resolve
    )
    summary = scheduler.poll_index_prices(_settings(index_prices_max_yahoo=7))
    assert summary == {
        "already": 0,
        "yahoo": 3,
        "tiingo": 0,
        "unpriced": 2,
        "deferred": 0,
        "failed": 0,
    }
    assert seen["tiingo"] is None and seen["tiingo_listings"] is None
    assert seen["max_yahoo"] == 7
    assert str(seen["since"]) == "2010-01-04"


def test_poll_index_prices_with_a_key_uses_tiingo_and_its_ledger(monkeypatch, tmp_path):
    from data_lake.ingestion.market import tiingo as tiingo_mod

    seen = {}

    def fake_resolve(**kwargs):
        seen.update(kwargs)
        return _fake_report(resolved_tiingo=4, deferred=1, failed={"XYZ": "boom"})

    monkeypatch.setattr(
        "data_lake.ingestion.market.index_pricing.resolve_index_prices", fake_resolve
    )
    monkeypatch.setattr(scheduler, "_tiingo_listings", lambda path: {"TWTR": ["listing"]})
    usage_file = tmp_path / "logs" / "tiingo-usage.json"
    summary = scheduler.poll_index_prices(
        _settings(tiingo_api_key="k", tiingo_usage_file=str(usage_file))
    )
    assert summary["tiingo"] == 4 and summary["deferred"] == 1 and summary["failed"] == 1
    assert isinstance(seen["tiingo"], tiingo_mod.TiingoConnector)
    assert seen["tiingo_listings"] == {"TWTR": ["listing"]}


def _patch_ipo_pricing(monkeypatch, report, seen, order):
    def fake_resolve(**kwargs):
        order.append("prices")
        seen["prices"] = kwargs
        return report

    def fake_dates(**kwargs):
        order.append("dates")
        seen["dates"] = kwargs
        return SimpleNamespace(from_ipo=5, from_tiingo=40, from_first_bar=2)

    monkeypatch.setattr("data_lake.ingestion.market.ipo_pricing.resolve_ipo_prices", fake_resolve)
    monkeypatch.setattr(
        "data_lake.ingestion.market.listing_dates.resolve_listing_dates", fake_dates
    )
    monkeypatch.setattr(scheduler, "_tiingo_listings", lambda path: {"CDAKQ": ["listing"]})


def test_poll_ipo_prices_prices_the_cohort_then_dates_every_listing(monkeypatch):
    seen, order = {}, []
    report = _fake_report(resolved_yahoo=6, unpriced=1, excluded={"spac": 3, "unit": 2})
    _patch_ipo_pricing(monkeypatch, report, seen, order)

    summary = scheduler.poll_ipo_prices(_settings(ipo_prices_max_yahoo=9))

    assert order == ["prices", "dates"]  # listed_on reads the IPO dates just priced
    assert summary == {
        "already": 0,
        "yahoo": 6,
        "tiingo": 0,
        "unpriced": 1,
        "excluded": 5,
        "deferred": 0,
        "failed": 0,
        "listed_from_ipo": 5,
        "listed_from_tiingo": 40,
        "listed_from_first_bar": 2,
    }
    assert str(seen["prices"]["since"]) == "2013-01-01"
    assert seen["prices"]["max_yahoo"] == 9
    assert seen["prices"]["tiingo"] is None  # no key: no Tiingo bars ...
    # ... but the public ticker list still tells dead listings from live ones
    assert seen["prices"]["tiingo_listings"] == {"CDAKQ": ["listing"]}
    assert seen["dates"]["tiingo_listings"] == {"CDAKQ": ["listing"]}


def test_poll_ipo_prices_with_a_key_uses_the_shared_tiingo_ledger(monkeypatch, tmp_path):
    from data_lake.ingestion.market import tiingo as tiingo_mod

    seen, order = {}, []
    _patch_ipo_pricing(monkeypatch, _fake_report(excluded={}), seen, order)
    usage_file = tmp_path / "logs" / "tiingo-usage.json"
    scheduler.poll_ipo_prices(_settings(tiingo_api_key="k", tiingo_usage_file=str(usage_file)))
    connector = seen["prices"]["tiingo"]
    assert isinstance(connector, tiingo_mod.TiingoConnector)


def test_tiingo_listings_are_cached_and_refreshed_weekly(monkeypatch, tmp_path):
    from data_lake.ingestion.market import tiingo as tiingo_mod

    downloads: list[int] = []

    def fake_fetch():
        downloads.append(1)
        return b"zip-bytes"

    monkeypatch.setattr(tiingo_mod, "fetch_supported_tickers", fake_fetch)
    monkeypatch.setattr(tiingo_mod, "parse_supported_tickers", lambda raw: {"raw": raw})
    cache = tmp_path / "logs" / "tiingo-supported-tickers.zip"
    now = datetime.now(UTC)

    assert scheduler._tiingo_listings(cache, now=now) == {"raw": b"zip-bytes"}
    assert scheduler._tiingo_listings(cache, now=now + timedelta(days=6)) == {"raw": b"zip-bytes"}
    assert len(downloads) == 1  # served from the cache inside the week
    scheduler._tiingo_listings(cache, now=now + timedelta(days=8))
    assert len(downloads) == 2
    # the refresh lands by replace: no partial download is ever left beside the cache
    assert [p.name for p in cache.parent.iterdir()] == [cache.name]


# --- market events: fundamentals rotation, earnings calendar, macro, buybacks ------------------

_SYMBOLS = [f"S{i:03d}" for i in range(300)]


def test_rotation_slice_covers_every_symbol_exactly_once_per_rotation():
    start = datetime(2026, 10, 10).date()
    slices = [scheduler.rotation_slice(_SYMBOLS, 7, start + timedelta(days=d)) for d in range(7)]
    seen = [s for day in slices for s in day]
    assert sorted(seen) == _SYMBOLS  # each symbol once, none missed
    assert all(slices)  # 300 symbols over 7 days: no day is empty
    # the same day of the next rotation is the same slice: stable across restarts
    assert scheduler.rotation_slice(_SYMBOLS, 7, start + timedelta(days=7)) == slices[0]


def test_rotation_slice_of_one_day_or_less_is_everything():
    today = datetime(2026, 10, 10).date()
    assert scheduler.rotation_slice(_SYMBOLS, 1, today) == _SYMBOLS
    assert scheduler.rotation_slice(_SYMBOLS, 0, today) == _SYMBOLS
    assert scheduler.rotation_slice([], 7, today) == []


def test_poll_fundamentals_fetches_only_todays_slice(monkeypatch):
    from data_lake.ingestion.market.yahoo_fundamentals import YahooFundamentalsConnector

    today = datetime(2026, 10, 10).date()
    monkeypatch.setattr(scheduler, "get_session", _sqlite_session_scope())
    monkeypatch.setattr(
        "data_lake.ingestion.market.yahoo_common.tracked_yahoo_symbols", lambda session: _SYMBOLS
    )
    fetched = []
    monkeypatch.setattr(
        YahooFundamentalsConnector,
        "fetch",
        lambda self, symbol="", **kw: fetched.append(symbol) or 2,
    )

    total = scheduler.poll_fundamentals(_settings(fundamentals_rotation_days=7), today=today)

    assert fetched == scheduler.rotation_slice(_SYMBOLS, 7, today)
    assert total == 2 * len(fetched)


class _Killed(BaseException):
    """A container recreated mid-run: nothing in the job gets to catch it."""


def _fundamentals_fetch_recorder(monkeypatch, symbols, *, die_after=None, bad=()):
    from data_lake.ingestion.market.yahoo_fundamentals import YahooFundamentalsConnector

    monkeypatch.setattr(scheduler, "get_session", _sqlite_session_scope())
    monkeypatch.setattr(
        "data_lake.ingestion.market.yahoo_common.tracked_yahoo_symbols", lambda session: symbols
    )
    fetched: list[str] = []

    def fetch(self, symbol="", **kw):
        if die_after is not None and len(fetched) == die_after:
            raise _Killed
        fetched.append(symbol)
        if symbol in bad:
            raise RuntimeError("yahoo said no")
        return 1

    monkeypatch.setattr(YahooFundamentalsConnector, "fetch", fetch)
    return fetched


def test_poll_fundamentals_resumes_a_slice_a_restart_cut_short(monkeypatch, tmp_path):
    """ibkr_trader on 2026-11-11: today's slice is 319 symbols, about 2 h 10 min of throttled
    Yahoo calls. The run that started after 17:28 was 1.5 h in when a merge redeploy recreated
    the container at 20:02, and the new process began the slice again from its first symbol --
    so a run only ever counted if it got 2 h with no restart, `fundamentals` had none in its
    record, and `ibkr-trader health` reported it never-run."""
    today = datetime(2026, 10, 10).date()
    settings = _settings(
        fundamentals_rotation_days=7, scheduler_health_file=str(tmp_path / "health.json")
    )
    due = scheduler.rotation_slice(_SYMBOLS, 7, today)
    first = _fundamentals_fetch_recorder(monkeypatch, _SYMBOLS, die_after=10)
    with pytest.raises(_Killed):
        scheduler.poll_fundamentals(settings, today=today)
    assert first == due[:10]

    resumed = _fundamentals_fetch_recorder(monkeypatch, _SYMBOLS)
    total = scheduler.poll_fundamentals(settings, today=today)

    assert resumed == due[10:]
    assert total == len(due) - 10


def test_poll_fundamentals_takes_the_slice_a_batch_per_run(monkeypatch, tmp_path):
    """ibkr_trader 2026-11-07 to 2026-12-02: one run took the whole slice and recorded
    nothing until its last symbol, so with restarts closer together than the slice took,
    `fundamentals` read stale for 25 days while it was fetching. Each run now takes at most
    a batch and ends, so a run is recorded every time one finishes."""
    today = datetime(2026, 10, 10).date()
    settings = _settings(
        fundamentals_rotation_days=1,
        fundamentals_batch_symbols=2,
        scheduler_health_file=str(tmp_path / "health.json"),
    )
    symbols = ["AAPL", "AMZN", "GOOG", "MSFT", "NVDA"]

    first = _fundamentals_fetch_recorder(monkeypatch, symbols)
    assert scheduler.poll_fundamentals(settings, today=today) == 2
    assert first == ["AAPL", "AMZN"]

    second = _fundamentals_fetch_recorder(monkeypatch, symbols)
    assert scheduler.poll_fundamentals(settings, today=today) == 2
    assert second == ["GOOG", "MSFT"]

    third = _fundamentals_fetch_recorder(monkeypatch, symbols)
    assert scheduler.poll_fundamentals(settings, today=today) == 1
    assert third == ["NVDA"]

    # The day's slice is done: later runs that day succeed with nothing to fetch.
    after = _fundamentals_fetch_recorder(monkeypatch, symbols)
    assert scheduler.poll_fundamentals(settings, today=today) == 0
    assert after == []


def test_poll_fundamentals_batch_of_zero_still_takes_one_symbol(monkeypatch, tmp_path):
    settings = _settings(
        fundamentals_rotation_days=1,
        fundamentals_batch_symbols=0,
        scheduler_health_file=str(tmp_path / "health.json"),
    )
    fetched = _fundamentals_fetch_recorder(monkeypatch, ["AAPL", "MSFT"])

    assert scheduler.poll_fundamentals(settings) == 1
    assert fetched == ["AAPL"]


def test_fundamentals_defaults_run_hourly_in_batches():
    """The defaults are the fix: a run an hour, each short enough to finish between the
    redeploys a merge-heavy day brings."""
    from ibkr_trader.config import Settings

    fields = Settings.model_fields
    assert fields["poll_fundamentals_hours"].default == 1
    assert fields["fundamentals_batch_symbols"].default == 60


def test_poll_fundamentals_starts_a_new_days_slice_from_its_first_symbol(monkeypatch, tmp_path):
    today = datetime(2026, 10, 10).date()
    settings = _settings(
        fundamentals_rotation_days=7, scheduler_health_file=str(tmp_path / "health.json")
    )
    _fundamentals_fetch_recorder(monkeypatch, _SYMBOLS)
    scheduler.poll_fundamentals(settings, today=today)

    # The same slot a rotation later is a new day: yesterday's progress must not empty it.
    later = today + timedelta(days=7)
    again = _fundamentals_fetch_recorder(monkeypatch, _SYMBOLS)
    scheduler.poll_fundamentals(settings, today=later)

    assert again == scheduler.rotation_slice(_SYMBOLS, 7, later)


def test_poll_fundamentals_retries_a_failed_symbol_on_resume(monkeypatch, tmp_path):
    """Only a symbol that landed counts as done: a database that was down for the whole first
    run must not leave the resumed one with nothing to do."""
    settings = _settings(
        fundamentals_rotation_days=1, scheduler_health_file=str(tmp_path / "health.json")
    )
    _fundamentals_fetch_recorder(monkeypatch, ["AAPL", "BAD", "MSFT"], bad={"BAD"})
    assert scheduler.poll_fundamentals(settings) == 2

    again = _fundamentals_fetch_recorder(monkeypatch, ["AAPL", "BAD", "MSFT"])
    assert scheduler.poll_fundamentals(settings) == 1
    assert again == ["BAD"]


def test_poll_fundamentals_survives_an_unreadable_progress_file(monkeypatch, tmp_path):
    (tmp_path / scheduler.FUNDAMENTALS_PROGRESS_FILE).write_text("{not json", encoding="utf-8")
    settings = _settings(
        fundamentals_rotation_days=1, scheduler_health_file=str(tmp_path / "health.json")
    )
    fetched = _fundamentals_fetch_recorder(monkeypatch, ["AAPL", "MSFT"])

    assert scheduler.poll_fundamentals(settings) == 2
    assert fetched == ["AAPL", "MSFT"]


def test_poll_fundamentals_skips_a_bad_symbol_but_fails_when_all_fail(monkeypatch):
    from data_lake.ingestion.market.yahoo_fundamentals import YahooFundamentalsConnector

    monkeypatch.setattr(scheduler, "get_session", _sqlite_session_scope())
    monkeypatch.setattr(
        "data_lake.ingestion.market.yahoo_common.tracked_yahoo_symbols",
        lambda session: ["AAPL", "BAD"],
    )

    def one_bad(self, symbol="", **kw):
        if symbol == "BAD":
            raise RuntimeError("yahoo said no")
        return 5

    monkeypatch.setattr(YahooFundamentalsConnector, "fetch", one_bad)
    assert scheduler.poll_fundamentals(_settings(fundamentals_rotation_days=1)) == 5

    def dead_db(self, symbol="", **kw):
        raise _operational_error()

    monkeypatch.setattr(YahooFundamentalsConnector, "fetch", dead_db)
    with pytest.raises(OperationalError):
        scheduler.poll_fundamentals(_settings(fundamentals_rotation_days=1))


def test_poll_earnings_calendar_passes_the_horizon(monkeypatch):
    from data_lake.ingestion.market.finnhub_earnings import FinnhubEarningsCalendarConnector

    seen = {}
    monkeypatch.setattr(
        FinnhubEarningsCalendarConnector, "fetch", lambda self, **kw: seen.update(kw) or 31
    )
    assert scheduler.poll_earnings_calendar(_settings(earnings_calendar_days_ahead=45)) == 31
    assert seen == {"days_ahead": 45}


def test_run_each_keeps_going_past_a_failure_and_returns_errors_in_order(caplog):
    first, second = RuntimeError("first"), ValueError("second")

    def run(item):
        if item == "a":
            raise first
        if item == "c":
            raise second
        return len(item)

    with caplog.at_level(logging.ERROR, logger=scheduler.logger.name):
        results, errors = scheduler._run_each(["a", "bb", "c", "dddd"], run, "x failed for %s")
    assert results == [("bb", 2), ("dddd", 4)]
    assert errors == [first, second]
    assert [r.getMessage() for r in caplog.records] == ["x failed for a", "x failed for c"]


def test_run_each_keeps_duplicate_items_apart():
    results, errors = scheduler._run_each(["A", "A"], lambda item: 3, "%s")
    assert results == [("A", 3), ("A", 3)]
    assert errors == []


def test_run_each_of_nothing_is_empty():
    assert scheduler._run_each([], lambda item: 1, "%s") == ([], [])


def test_run_macro_runs_every_source_and_summarises():
    parts = [("fred_series", lambda: 3), ("fomc", lambda: 16)]
    assert scheduler.run_macro(_settings(), parts=parts) == {"fred_series": 3, "fomc": 16}


def test_run_macro_runs_the_rest_after_a_failure_then_fails_the_job():
    ran = []

    def no_key():
        raise RuntimeError("FRED_API_KEY is not set")

    parts = [
        ("fred_series", no_key),
        ("fomc", lambda: ran.append("fomc") or 16),
        ("boc_rate", lambda: ran.append("boc") or 4),
    ]
    with pytest.raises(RuntimeError, match="FRED_API_KEY"):
        scheduler.run_macro(_settings(), parts=parts)
    assert ran == ["fomc", "boc"]  # a missing FRED key never stops the keyless sources


def test_run_macro_reraises_the_first_error_unwrapped_so_a_dead_db_is_retried():
    def dead_db():
        raise _operational_error()

    with pytest.raises(OperationalError):
        scheduler.run_macro(_settings(), parts=[("fomc", dead_db), ("boc_rate", lambda: 1)])


def test_macro_parts_wire_each_connector_to_its_settings(monkeypatch):
    from data_lake.ingestion.macro import bank_of_canada, fomc, fred

    calls = {}

    def recorder(name, result):
        def fetch(self, **kw):
            calls[name] = kw
            return result

        return fetch

    monkeypatch.setattr(fred.FredSeriesConnector, "fetch", recorder("series", 1))
    monkeypatch.setattr(fred.FredReleaseCalendarConnector, "fetch", recorder("releases", 2))
    monkeypatch.setattr(fomc.FomcCalendarConnector, "fetch", recorder("fomc", 3))
    monkeypatch.setattr(bank_of_canada.BankOfCanadaRateConnector, "fetch", recorder("rate", 4))
    monkeypatch.setattr(
        bank_of_canada.BankOfCanadaScheduleConnector, "fetch", recorder("schedule", 5)
    )

    summary = scheduler.run_macro(_settings(fred_series=["DGS10"], fred_release_ids=[50]))

    assert summary == {
        "fred_series": 1,
        "fred_releases": 2,
        "fomc": 3,
        "boc_rate": 4,
        "boc_schedule": 5,
    }
    assert calls["series"] == {"series_ids": ["DGS10"]}
    assert calls["releases"] == {"release_ids": [50]}


def test_poll_buybacks_sweeps_every_tracked_symbol(monkeypatch):
    from data_lake.ingestion.market.sec_xbrl import SecFactsConnector

    monkeypatch.setattr(scheduler, "get_session", _sqlite_session_scope())
    monkeypatch.setattr(
        "data_lake.ingestion.market.yahoo_common.tracked_yahoo_symbols",
        lambda session: ["AAPL", "RY.TO"],
    )
    seen = {}
    monkeypatch.setattr(SecFactsConnector, "fetch", lambda self, **kw: seen.update(kw) or 12)
    assert scheduler.poll_buybacks() == 12
    assert seen == {"symbols": ["AAPL", "RY.TO"]}


def test_event_calendars_fire_on_startup_and_the_sweeps_wait():
    job_health.reset()
    before = datetime.now(UTC)
    jobs = {j.id: j for j in scheduler.build_scheduler(settings=_settings()).get_jobs()}
    startup_window = len(jobs) * timedelta(seconds=scheduler.STARTUP_STAGGER_SECONDS)
    for job_id in ("earnings_calendar_poll", "macro_poll"):
        assert jobs[job_id].next_run_time <= before + startup_window
    assert jobs["fundamentals_poll"].next_run_time >= before + timedelta(hours=24)
    assert jobs["buybacks_poll"].next_run_time >= before + timedelta(hours=168)


def test_job_catalog_offers_every_scheduled_job_by_its_health_label():
    job_health.reset()
    scheduler.build_scheduler(settings=_settings())
    scheduled = set(job_health.snapshot()["jobs"])
    assert set(scheduler.job_catalog(settings=_settings())) == scheduled


def test_job_catalog_neither_runs_nor_records_anything(monkeypatch):
    job_health.reset()
    ran = []
    monkeypatch.setattr(scheduler, "poll_social_job", lambda *a: ran.append("social"))
    jobs = scheduler.job_catalog(settings=_settings())
    assert ran == []
    assert job_health.snapshot()["jobs"] == {}
    jobs["social"]()  # the catalog hands back the job itself, unguarded
    assert ran == ["social"]


def test_the_ui_offers_every_scheduler_job_but_the_paper_loop():
    from ibkr_trader.web.tasks import SCHEDULER_JOBS

    jobs = scheduler.job_catalog(settings=_settings())
    assert "paper" in jobs
    assert set(SCHEDULER_JOBS) == set(jobs) - {"paper"}

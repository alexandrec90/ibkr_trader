"""CLI tests: universe parsing, argument validation, output formatters, and the DB-backed
`backtest compare` command. Hermetic — no network, no Postgres (compare runs against a
monkeypatched in-memory SQLite session)."""

import re
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
import typer
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from typer import rich_utils
from typer.testing import CliRunner

from ibkr_trader import cli
from ibkr_trader.db.models import BacktestRun, Base

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide_rich_panels(monkeypatch):
    """Pin a wide console so rich never wraps error messages mid-substring.

    At the default captured width (80) the wrap point depends on the tmp_path length, so
    substring asserts like "TICKER,search term" would pass or fail by path-length luck.
    """
    monkeypatch.setattr(rich_utils, "MAX_WIDTH", 500)


def _all_output(result) -> str:
    return result.output + result.stderr


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(text: str) -> str:
    """Strip ANSI escape codes — typer's rich error panels style option names mid-string."""
    return _ANSI.sub("", text)


# --- _read_universe -------------------------------------------------------------------


def test_read_universe_symbols_override_file(tmp_path):
    universe_file = tmp_path / "u.txt"
    universe_file.write_text("msft\n")
    assert cli._read_universe(str(universe_file), "aapl, ry.to ,") == ["AAPL", "RY.TO"]


def test_read_universe_reads_file_one_per_line(tmp_path):
    universe_file = tmp_path / "u.txt"
    universe_file.write_text("aapl\n\n xiu.to \n")
    assert cli._read_universe(str(universe_file), "") == ["AAPL", "XIU.TO"]


def test_read_universe_missing_file_is_bad_parameter(tmp_path):
    with pytest.raises(typer.BadParameter, match="cannot read"):
        cli._read_universe(str(tmp_path / "nope.txt"), "")


def test_read_universe_empty_file_is_bad_parameter(tmp_path):
    universe_file = tmp_path / "u.txt"
    universe_file.write_text("\n\n")
    with pytest.raises(typer.BadParameter, match="empty universe"):
        cli._read_universe(str(universe_file), "")


# --- argument validation / stub exit codes --------------------------------------------


def test_help_lists_command_groups():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    for group in ("ingest", "backtest", "train", "snapshot"):
        assert group in result.output


def test_ingest_prices_unknown_source_is_refused():
    result = runner.invoke(cli.app, ["ingest", "prices", "AAPL", "--source", "bogus"])
    assert result.exit_code == 2
    assert "unknown source" in _all_output(result)


def test_backtest_run_unknown_strategy_is_refused():
    result = runner.invoke(cli.app, ["backtest", "run", "--strategy", "nope", "--symbols", "AAPL"])
    assert result.exit_code == 2
    assert "unknown allocator" in _all_output(result)


@pytest.mark.parametrize(
    "args",
    [
        ["backtest", "run", "--symbols", "AAPL"],
        ["backtest", "oos", "--end", "2025-01-01", "--symbols", "AAPL"],
        ["train", "run", "--end", "2025-01-01", "--symbols", "AAPL"],
    ],
)
def test_min_history_days_must_be_positive(args):
    result = runner.invoke(cli.app, [*args, "--min-history-days", "0"])
    assert result.exit_code == 2
    assert "range x>=1" in _all_output(result)


def test_backtest_run_flows_history_floor_into_config(monkeypatch):
    from ibkr_trader.backtest import engine as engine_mod

    seen = {}

    def fake_run(self, strategy, universe, start, end, *, config, persist):
        seen["floor"] = config.eligibility.min_history_days
        return SimpleNamespace()

    monkeypatch.setattr(engine_mod.BacktestEngine, "run", fake_run)
    monkeypatch.setattr(cli, "_print_backtest_result", lambda result, account: None)
    result = runner.invoke(
        cli.app,
        ["backtest", "run", "--symbols", "AAPL", "--min-history-days", "63"],
    )
    assert result.exit_code == 0
    assert seen["floor"] == 63


def test_backtest_run_flows_eval_start_into_config(monkeypatch):
    from datetime import date

    from ibkr_trader.backtest import engine as engine_mod

    seen = {}

    def fake_run(self, strategy, universe, start, end, *, config, persist):
        seen["eval_start"] = config.eval_start
        return SimpleNamespace()

    monkeypatch.setattr(engine_mod.BacktestEngine, "run", fake_run)
    monkeypatch.setattr(cli, "_print_backtest_result", lambda result, account: None)
    result = runner.invoke(
        cli.app,
        [
            "backtest",
            "run",
            "--symbols",
            "AAPL",
            "--start",
            "2008-06-01",
            "--eval-start",
            "2010-01-01",
        ],
    )
    assert result.exit_code == 0
    assert seen["eval_start"] == date(2010, 1, 1)


def test_backtest_run_eval_start_default_is_none(monkeypatch):
    from ibkr_trader.backtest import engine as engine_mod

    seen = {}

    def fake_run(self, strategy, universe, start, end, *, config, persist):
        seen["eval_start"] = config.eval_start
        return SimpleNamespace()

    monkeypatch.setattr(engine_mod.BacktestEngine, "run", fake_run)
    monkeypatch.setattr(cli, "_print_backtest_result", lambda result, account: None)
    result = runner.invoke(cli.app, ["backtest", "run", "--symbols", "AAPL"])
    assert result.exit_code == 0
    assert seen["eval_start"] is None


@pytest.mark.parametrize(
    "args",
    [
        ["--eval-start", "not-a-date"],
        ["--start", "2010-01-01", "--eval-start", "2010-01-01"],  # needs warm-up bars before it
        ["--start", "2015-01-01", "--eval-start", "2012-01-01"],
    ],
)
def test_backtest_run_bad_eval_start_is_refused(args):
    result = runner.invoke(cli.app, ["backtest", "run", "--symbols", "AAPL", *args])
    assert result.exit_code != 0
    assert "--eval-start" in _plain(_all_output(result))


def test_backtest_oos_flows_history_floor_into_config(monkeypatch):
    from ibkr_trader.backtest import oos as oos_mod
    from ibkr_trader.db import session as session_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    def fake_oos(session, universe, start, end, **kwargs):
        seen["floors"] = [c.eligibility.min_history_days for c in kwargs["configs"]]
        seen["accounts"] = {c.account for c in kwargs["configs"]}
        return [
            SimpleNamespace(
                n_folds=1, eval_start=date(2023, 1, 31), test_end=date(2023, 6, 30), results=[]
            )
            for _ in kwargs["configs"]
        ]

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(oos_mod, "run_oos_backtests", fake_oos)
    base = ["backtest", "oos", "--end", "2025-01-01", "--symbols", "AAPL"]
    result = runner.invoke(cli.app, [*base, "--min-history-days", "63"])
    assert result.exit_code == 0, _all_output(result)
    assert seen["floors"] == [63]

    # repeated floors share one fit; each prints under its own header, smallest first
    sweep = ["--min-history-days", "252", "--min-history-days", "21", "--min-history-days", "21"]
    result = runner.invoke(cli.app, [*base, *sweep])
    assert result.exit_code == 0, _all_output(result)
    assert seen["floors"] == [21, 252]
    assert len(seen["accounts"]) == 1  # only the floor differs between the configs
    out = _plain(_all_output(result))
    assert out.index("holding floor 21d") < out.index("holding floor 252d")


def test_factor_report_cli_prints_summary_and_passes_run_id(monkeypatch):
    import pandas as pd

    from ibkr_trader.backtest import factor_report as report_mod
    from ibkr_trader.db import session as session_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    def fake_report(session, run_id, **kwargs):
        seen["run_id"] = run_id
        return {
            "metadata": {"run_id": run_id, "strategy": "ml_lt_ridge_oos"},
            "diagnostics": {"clean_rows": 10, "input_rows": 12},
            "mean_ic": pd.DataFrame({"mean_ic": [0.05]}, index=["21D"]),
            "quantile_returns": pd.DataFrame({"21D": [0.01]}, index=["Q5"]),
            "quantile_diagnostics": pd.DataFrame(
                {"q5_minus_q1": [0.02], "monotonic_ish": [True]}, index=["21D"]
            ),
            "turnover": pd.DataFrame({"mean": [0.25]}, index=["1M"]),
            "artifacts": [],
        }

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(report_mod, "generate_factor_report", fake_report)

    result = runner.invoke(cli.app, ["backtest", "factor-report", "--run-id", "42"])

    assert result.exit_code == 0
    assert seen["run_id"] == 42
    assert "OOS factor report" in result.output
    assert "mean rank IC" in result.output


def test_train_run_flows_history_floor_into_limits(monkeypatch, tmp_path):
    from ibkr_trader.db import session as session_mod
    from ibkr_trader.signals import train as train_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    def fake_train(session, universe, start, end, **kwargs):
        seen["floor"] = kwargs["limits"].min_history_days
        seen["search"] = kwargs["search"]
        seen["n_trials"] = kwargs["n_trials"]
        return SimpleNamespace(metadata={}, artifact_dir=tmp_path / "v-test")

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(train_mod, "train_from_db", fake_train)
    monkeypatch.setattr(cli, "_print_train_summary", lambda metadata: None)
    result = runner.invoke(
        cli.app,
        [
            "train",
            "run",
            "--end",
            "2025-01-01",
            "--symbols",
            "AAPL",
            "--min-history-days",
            "63",
            "--search",
            "grid",
            "--n-trials",
            "9",
        ],
    )
    assert result.exit_code == 0
    assert seen["floor"] == 63
    assert seen["search"] == "grid"
    assert seen["n_trials"] == 9


def test_model_universe_defaults_to_the_point_in_time_sp500_plus_etfs():
    from ibkr_trader.signals.portfolio import BROAD_ETF_SYMBOLS

    spec = cli._model_universe("sp500", "")
    assert spec.index_code == "SP500"
    assert spec.symbols == tuple(sorted(BROAD_ETF_SYMBOLS))  # ETFs only: no survivor names
    assert not spec.ipo_cohort
    assert cli._model_universe(" SP500 ", "").index_code == "SP500"
    with_ipos = cli._model_universe("SP500+IPOs", "")
    assert (with_ipos.index_code, with_ipos.symbols, with_ipos.ipo_cohort) == (
        "SP500",
        spec.symbols,
        True,
    )


def test_model_universe_file_or_symbols_is_a_curated_list(tmp_path):
    from ibkr_trader.backtest.universe import UniverseSpec

    universe_file = tmp_path / "u.txt"
    universe_file.write_text("msft\n")
    assert cli._model_universe(str(universe_file), "") == UniverseSpec(("MSFT",))
    # --symbols wins even over the sp500 default
    assert cli._model_universe("sp500", "aapl,xeqt") == UniverseSpec(("AAPL", "XEQT"))


def test_train_run_defaults_to_point_in_time_and_keeps_young_listings(monkeypatch, tmp_path):
    from ibkr_trader.db import session as session_mod
    from ibkr_trader.signals import train as train_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    def fake_train(session, universe, start, end, **kwargs):
        seen["universe"] = universe
        seen["floor"] = kwargs["limits"].min_history_days
        return SimpleNamespace(metadata={}, artifact_dir=tmp_path / "v-test")

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(train_mod, "train_from_db", fake_train)
    monkeypatch.setattr(cli, "_print_train_summary", lambda metadata: None)
    result = runner.invoke(cli.app, ["train", "run", "--end", "2025-01-01"])
    assert result.exit_code == 0, _all_output(result)
    assert seen["universe"].index_code == "SP500"
    assert seen["universe"].ipo_cohort  # fresh listings are training rows by default
    assert "XEQT" in seen["universe"].symbols
    assert seen["floor"] == 1


def test_backtest_oos_defaults_to_point_in_time_and_keeps_the_holding_floor(monkeypatch):
    from ibkr_trader.backtest import oos as oos_mod
    from ibkr_trader.db import session as session_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    def fake_oos(session, universe, start, end, **kwargs):
        seen["index_code"] = universe.index_code
        seen["ipo_cohort"] = universe.ipo_cohort
        (config,) = kwargs["configs"]
        seen["floor"] = config.eligibility.min_history_days
        return [
            SimpleNamespace(
                n_folds=1, eval_start=date(2023, 1, 31), test_end=date(2023, 6, 30), results=[]
            )
        ]

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(oos_mod, "run_oos_backtests", fake_oos)
    result = runner.invoke(cli.app, ["backtest", "oos", "--end", "2025-01-01"])
    assert result.exit_code == 0, _all_output(result)
    assert seen["index_code"] == "SP500"
    assert seen["ipo_cohort"]  # judged on the universe it trains on
    assert seen["floor"] == 252  # what may be held is unchanged policy (ML-09)


def test_train_run_can_project_artifact_to_local_mlflow(monkeypatch, tmp_path):
    from ibkr_trader.db import session as session_mod
    from ibkr_trader.signals import tracking as tracking_mod
    from ibkr_trader.signals import train as train_mod

    seen = {}

    @contextmanager
    def fake_session():
        yield object()

    artifact_dir = tmp_path / "models" / "ml_lt" / "v1"

    def fake_train(*args, **kwargs):
        return SimpleNamespace(metadata={}, artifact_dir=artifact_dir)

    def fake_track(path, tracking_dir):
        seen["artifact_dir"] = path
        seen["tracking_dir"] = tracking_dir
        return SimpleNamespace(run_id="run-123", tracking_uri=tracking_dir.resolve().as_uri())

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    monkeypatch.setattr(train_mod, "train_from_db", fake_train)
    monkeypatch.setattr(tracking_mod, "log_training_run", fake_track)
    monkeypatch.setattr(cli, "_print_train_summary", lambda metadata: None)
    mlflow_dir = tmp_path / "tracking"
    result = runner.invoke(
        cli.app,
        [
            "train",
            "run",
            "--end",
            "2025-01-01",
            "--symbols",
            "AAPL",
            "--track-mlflow",
            "--mlflow-dir",
            str(mlflow_dir),
        ],
    )

    assert result.exit_code == 0
    assert seen == {"artifact_dir": artifact_dir, "tracking_dir": mlflow_dir}
    assert "MLflow: run run-123" in result.output
    assert mlflow_dir.resolve().as_uri() in result.output


def test_train_run_rejects_unknown_search():
    result = runner.invoke(
        cli.app,
        ["train", "run", "--end", "2025-01-01", "--search", "random"],
    )
    assert result.exit_code == 2
    assert "optuna" in _plain(_all_output(result))
    assert "grid" in _plain(_all_output(result))


def test_train_report_without_artifact_exits_nonzero(tmp_path):
    result = runner.invoke(cli.app, ["train", "report", "--models-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "no trained model found" in _all_output(result)


class _FakeCheckBroker:
    """Stands in for IbkrBroker in `ibkr-check`; class attributes steer one test."""

    connect_error: Exception | None = None
    quote_error: Exception | None = None
    quote_last = 101.5
    instances: list["_FakeCheckBroker"] = []  # the fixture's subclass gets its own list

    def __init__(self):
        self.account_id = ""
        self.connected_readonly = None
        self.disconnected = False
        self.quoted = None
        type(self).instances.append(self)

    def connect(self, *, readonly=True):
        self.connected_readonly = readonly
        if self.connect_error is not None:
            raise self.connect_error
        self.account_id = "DU1234567"

    def disconnect(self):
        self.disconnected = True

    def server_time(self):
        return datetime(2026, 10, 26, 14, 0, tzinfo=UTC)

    def managed_accounts(self):
        return ["DU1234567"]

    def account_summary(self):
        return {
            "NetLiquidation:CAD": "1000000",
            "CashBalance:CAD": "5",
            "AccountType": "INDIVIDUAL",
        }

    def positions(self):
        return []

    def delayed_quote(self, symbol, currency="USD"):
        from ibkr_trader.execution.ibkr_broker import Quote

        self.quoted = (symbol, currency)
        if self.quote_error is not None:
            raise self.quote_error
        nan = float("nan")
        return Quote(symbol, currency, nan, nan, self.quote_last, nan, 3)


@pytest.fixture
def check_broker(monkeypatch):
    class Broker(_FakeCheckBroker):
        instances: list[_FakeCheckBroker] = []

    monkeypatch.setattr("ibkr_trader.execution.ibkr_broker.IbkrBroker", Broker)
    return Broker


def test_ibkr_check_prints_the_session_without_full_account_ids(check_broker):
    result = runner.invoke(cli.app, ["ibkr-check"])

    assert result.exit_code == 0, result.output
    (broker,) = check_broker.instances
    assert broker.connected_readonly is True
    assert broker.disconnected
    assert broker.quoted == ("SPY", "USD")
    assert "2026-10-26T14:00:00+00:00" in result.output
    assert "DU…567" in result.output
    assert "DU1234567" not in result.output
    assert "NetLiquidation:CAD" in result.output
    assert "CashBalance" not in result.output  # only the headline tags
    assert "positions:        0" in result.output
    assert "quote SPY (USD, market data type 3)" in result.output
    assert "last 101.50" in result.output
    assert "bid n/a" in result.output


def test_ibkr_check_passes_symbol_and_currency(check_broker):
    result = runner.invoke(cli.app, ["ibkr-check", "--symbol", "XIU", "--currency", "CAD"])

    assert result.exit_code == 0, result.output
    assert check_broker.instances[0].quoted == ("XIU", "CAD")


def test_ibkr_check_fails_with_the_gateway_advice(check_broker):
    from ibkr_trader.gateway_watch import GatewayNotLoggedIn

    check_broker.connect_error = GatewayNotLoggedIn("no API handshake with gw:4004: TimeoutError")

    result = runner.invoke(cli.app, ["ibkr-check"])

    assert result.exit_code == 1
    assert "Paper gateway not logged in" in result.output
    assert "TimeoutError" in result.output
    assert "IBKR Mobile" in result.output
    assert not check_broker.instances[0].disconnected  # nothing was opened


def test_ibkr_check_fails_on_a_config_refusal(check_broker):
    check_broker.connect_error = RuntimeError("IBKR_PAPER_ACCOUNT is not configured.")

    result = runner.invoke(cli.app, ["ibkr-check"])

    assert result.exit_code == 1
    assert "IBKR_PAPER_ACCOUNT is not configured" in result.output


@pytest.mark.parametrize(
    ("attr", "value", "warning"),
    [
        ("quote_error", RuntimeError("IBKR could not resolve NOPE (USD) to one stock."), "NOPE"),
        ("quote_last", float("nan"), "no delayed price for SPY"),
    ],
)
def test_ibkr_check_missing_quote_is_only_a_warning(check_broker, attr, value, warning):
    setattr(check_broker, attr, value)

    result = runner.invoke(cli.app, ["ibkr-check"])

    assert result.exit_code == 0, result.output
    assert "warning:" in result.output
    assert warning in result.output
    assert check_broker.instances[0].disconnected


class _FakePaperBroker:
    def __init__(self):
        self.disconnected = False
        self.cancelled = []

    def disconnect(self):
        self.disconnected = True

    def sync_orders(self):
        return SimpleNamespace(orders_updated=1, executions_added=2, working=0, unmatched=0)

    def cancel_order(self, order_id):
        if order_id == 404:
            raise ValueError("no order 404")
        self.cancelled.append(order_id)


def _plan():
    from ibkr_trader.paper import PaperPlan, PlannedTrade

    trade = PlannedTrade(
        instrument_id=1,
        symbol="AAPL",
        currency="USD",
        side="BUY",
        quantity=178,
        price=100.0,
        price_cad=140.0,
        target_weight=0.2,
        current_weight=0.0,
    )
    return PaperPlan(
        strategy="momentum_lt",
        model_version="1",
        asof=date(2026, 10, 27),
        latest_bar_date=date(2026, 10, 26),
        stale_days=1,
        cash_cad=100_000.0,
        value_cad=100_000.0,
        weights={1: 0.2},
        trades=[trade],
        unmapped_positions=["ZZZZ (USD)"],
        invalid_series={"JUNK": "row 3: frame failed close_within_high_low"},
    )


@pytest.fixture
def paper_broker(monkeypatch):
    broker = _FakePaperBroker()
    seen = {}

    def connect(*, readonly):
        seen["readonly"] = readonly
        return broker

    monkeypatch.setattr(cli, "_connect_or_exit", connect)
    broker.seen = seen
    return broker


def test_the_paper_group_exposes_its_commands():
    commands = {
        c.name or c.callback.__name__: c.callback for c in cli.paper_app.registered_commands
    }

    assert commands == {
        "plan": cli.paper_plan,
        "rebalance": cli.paper_rebalance,
        "sync": cli.paper_sync,
        "cancel": cli.paper_cancel,
        "halt": cli.paper_halt,
        "resume": cli.paper_resume,
    }


def test_paper_sync_lists_working_orders(monkeypatch, paper_broker):
    row = SimpleNamespace(
        id=7,
        side=SimpleNamespace(value="BUY"),
        quantity=178.0,
        raw={"symbol": "AAPL"},
        instrument_id=1,
        status="Submitted",
        filled_quantity=None,
    )
    monkeypatch.setattr("ibkr_trader.db.session.get_session", _fake_session)
    monkeypatch.setattr("ibkr_trader.execution.ledger.working_orders", lambda s, env: [row])

    result = runner.invoke(cli.app, ["paper", "sync"])

    assert result.exit_code == 0, result.output
    assert paper_broker.seen["readonly"] is False
    assert "synced: 1 order(s) updated, 2 fill(s) recorded" in result.output
    assert "#7 BUY 178 AAPL Submitted (filled 0)" in result.output
    assert paper_broker.disconnected


@contextmanager
def _fake_session():
    yield SimpleNamespace()


def test_paper_plan_is_a_read_only_dry_run(monkeypatch, paper_broker):
    from ibkr_trader import paper

    calls = {}

    def fake_run(broker, settings, **kwargs):
        calls.update(kwargs)
        return paper.RebalanceResult("dry-run", "1 trade(s) planned", _plan())

    monkeypatch.setattr(paper, "run_rebalance", fake_run)

    result = runner.invoke(cli.app, ["paper", "plan"])

    assert result.exit_code == 0, result.output
    assert paper_broker.seen["readonly"] is True
    assert calls["dry_run"] is True and calls["force"] is True
    assert "BUY     178 AAPL" in result.output
    assert "20% invested" in result.output
    assert "ZZZZ (USD) matches no stored instrument" in result.output
    assert "left out JUNK, its bars failed validation" in result.output
    assert paper_broker.disconnected


def test_paper_plan_reports_a_blocked_plan(monkeypatch, paper_broker):
    from ibkr_trader import paper

    def blocked(*args, **kwargs):
        raise paper.PaperTradingBlocked("newest daily bar is 9 days old")

    monkeypatch.setattr(paper, "run_rebalance", blocked)

    result = runner.invoke(cli.app, ["paper", "plan"])

    assert result.exit_code == 1
    assert "9 days old" in result.output
    assert paper_broker.disconnected


def test_paper_rebalance_syncs_then_trades(monkeypatch, paper_broker):
    from ibkr_trader import paper

    calls = {}

    def fake_run(broker, settings, **kwargs):
        calls.update(kwargs)
        return paper.RebalanceResult("rebalanced", "1 order(s) sent, 0 refused", _plan(), [7])

    monkeypatch.setattr(paper, "run_rebalance", fake_run)

    result = runner.invoke(cli.app, ["paper", "rebalance", "--force"])

    assert result.exit_code == 0, result.output
    assert paper_broker.seen["readonly"] is False
    assert calls["force"] is True
    assert "synced: 1 order(s) updated, 2 fill(s) recorded" in result.output
    assert "rebalanced: 1 order(s) sent" in result.output


def test_paper_rebalance_fails_loudly_on_a_refusal(monkeypatch, paper_broker):
    from ibkr_trader import paper

    def refused(*args, **kwargs):
        raise paper.PaperRebalanceIncomplete("1 order(s) sent, 1 refused")

    monkeypatch.setattr(paper, "run_rebalance", refused)

    result = runner.invoke(cli.app, ["paper", "rebalance"])

    assert result.exit_code == 1
    assert "1 refused" in result.output
    assert paper_broker.disconnected


def test_paper_cancel(paper_broker):
    assert runner.invoke(cli.app, ["paper", "cancel", "7"]).exit_code == 0
    assert paper_broker.cancelled == [7]

    result = runner.invoke(cli.app, ["paper", "cancel", "404"])
    assert result.exit_code == 1
    assert "no order 404" in result.output


def test_paper_halt_and_resume_toggle_the_halt_file(monkeypatch, tmp_path):
    from ibkr_trader.config import Settings

    halt = tmp_path / "logs" / "TRADING_HALT"
    monkeypatch.setattr(
        "ibkr_trader.config.get_settings",
        lambda: Settings(_env_file=None, trading_halt_file=str(halt)),
    )

    assert runner.invoke(cli.app, ["paper", "halt"]).exit_code == 0
    assert halt.exists()
    result = runner.invoke(cli.app, ["paper", "resume"])
    assert result.exit_code == 0
    assert not halt.exists()
    assert "still true" not in result.output
    assert runner.invoke(cli.app, ["paper", "resume"]).exit_code == 0  # idempotent


def test_paper_resume_warns_when_the_env_flag_still_halts(monkeypatch, tmp_path):
    from ibkr_trader.config import Settings

    monkeypatch.setattr(
        "ibkr_trader.config.get_settings",
        lambda: Settings(
            _env_file=None, trading_halted=True, trading_halt_file=str(tmp_path / "H")
        ),
    )

    result = runner.invoke(cli.app, ["paper", "resume"])

    assert "TRADING_HALTED is still true" in result.output


@pytest.mark.parametrize(
    ("account", "masked"),
    [("DU1234567", "DU…567"), ("U12345678", "U1…678"), ("DU12", "…"), ("", "…")],
)
def test_mask_account(account, masked):
    assert cli._mask_account(account) == masked


def test_serve_starts_the_scheduler(monkeypatch):
    """serve delegates to the scheduler (patched here so it doesn't actually block)."""
    started = {}

    def fake_serve(*, migrate):
        started["called"] = True
        started["migrate"] = migrate

    monkeypatch.setattr("ibkr_trader.scheduler.serve", fake_serve)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert started == {"called": True, "migrate": False}


def test_serve_migrate_asks_the_scheduler_to_migrate_first(monkeypatch):
    """The deployed container passes --migrate (docker-compose.yml); a bare `serve` run by
    hand against a database leaves its schema alone."""
    seen = {}
    monkeypatch.setattr(
        "ibkr_trader.scheduler.serve", lambda *, migrate: seen.setdefault("migrate", migrate)
    )
    result = runner.invoke(cli.app, ["serve", "--migrate"])
    assert result.exit_code == 0, result.output
    assert seen == {"migrate": True}


def test_ingest_finnhub_news_reports_error_cleanly(monkeypatch):
    """Missing key must exit 1 with a readable message, not a traceback."""
    from data_lake.ingestion.news import finnhub_news

    def boom(self, **kwargs):
        raise RuntimeError("FINNHUB_KEY is not set (see .env.example)")

    monkeypatch.setattr(finnhub_news.FinnhubNewsConnector, "fetch", boom)
    result = runner.invoke(cli.app, ["ingest", "finnhub-news", "AAPL"])
    assert result.exit_code == 1
    assert "FINNHUB_KEY" in result.output


def test_ingest_finnhub_news_reports_count(monkeypatch):
    from data_lake.ingestion.news import finnhub_news

    monkeypatch.setattr(finnhub_news.FinnhubNewsConnector, "fetch", lambda self, **kw: 7)
    result = runner.invoke(cli.app, ["ingest", "finnhub-news", "AAPL"])
    assert result.exit_code == 0
    assert "upserted 7 articles" in result.output


def test_ingest_social_loads_every_platform_by_default(monkeypatch):
    from data_lake.ingestion.social import social_scraper

    seen = {}
    monkeypatch.setattr(
        social_scraper.SocialScraperConnector,
        "fetch",
        lambda self, **kw: seen.update(kw) or 9,
    )
    result = runner.invoke(cli.app, ["ingest", "social"])
    assert result.exit_code == 0
    assert "upserted 9 posts" in result.output
    assert seen == {"platforms": None}


def test_ingest_social_narrows_to_the_platforms_given(monkeypatch):
    from data_lake.ingestion.social import social_scraper

    seen = {}
    monkeypatch.setattr(
        social_scraper.SocialScraperConnector,
        "fetch",
        lambda self, **kw: seen.update(kw) or 0,
    )
    result = runner.invoke(cli.app, ["ingest", "social", "--platform", "reddit", "--platform", "x"])
    assert result.exit_code == 0
    assert seen == {"platforms": ["reddit", "x"]}


def test_ingest_social_reports_a_missing_export_cleanly(monkeypatch):
    """No export in the archive must exit 1 with the connector's reason, not a traceback."""
    from data_lake.ingestion.social import social_scraper

    def boom(self, **kwargs):
        raise social_scraper.SocialScraperDatasetMissing("no 'social_scraper_posts' manifest")

    monkeypatch.setattr(social_scraper.SocialScraperConnector, "fetch", boom)
    result = runner.invoke(cli.app, ["ingest", "social"])
    assert result.exit_code == 1
    assert "social_scraper_posts" in result.output
    # Called directly too: the exit is the command's own, not something Typer adds.
    with pytest.raises(typer.Exit) as exited:
        cli.ingest_social(platform=["reddit"])
    assert exited.value.exit_code == 1


def test_ingest_finnhub_backfill_delegates_to_scheduler_helper(monkeypatch):
    import ibkr_trader.scheduler as scheduler

    seen = {}

    def fake_backfill(universe_file, **kwargs):
        seen["file"] = universe_file
        seen["kwargs"] = kwargs
        return 9

    monkeypatch.setattr(scheduler, "backfill_finnhub_news", fake_backfill)
    result = runner.invoke(
        cli.app,
        ["ingest", "finnhub-backfill", "--days", "120", "--max-requests", "50"],
    )
    assert result.exit_code == 0
    assert "upserted 9 articles" in result.output
    assert seen["file"] == "tickers.txt"
    assert seen["kwargs"]["backfill_days"] == 120
    assert seen["kwargs"]["max_requests"] == 50


def test_ingest_finnhub_backfill_reports_error_cleanly(monkeypatch):
    import ibkr_trader.scheduler as scheduler

    def boom(universe_file, **kwargs):
        raise RuntimeError("FINNHUB_KEY is not set (see .env.example)")

    monkeypatch.setattr(scheduler, "backfill_finnhub_news", boom)
    result = runner.invoke(cli.app, ["ingest", "finnhub-backfill"])
    assert result.exit_code == 1
    assert "FINNHUB_KEY" in result.output


def test_score_sentiment_command_reports_counts(monkeypatch):
    import ibkr_trader.scheduler as scheduler

    monkeypatch.setattr(
        scheduler,
        "run_sentiment_scoring",
        lambda: {"news_articles": 5, "social_posts": 2},
    )
    result = runner.invoke(cli.app, ["score-sentiment"])
    assert result.exit_code == 0
    assert "news_articles" in result.output


def test_ingest_finnhub_news_batch_uses_universe_file(monkeypatch):
    import ibkr_trader.scheduler as scheduler

    seen = {}

    def fake_poll(universe_file, spacing_seconds, **kw):
        seen["file"] = universe_file
        seen["spacing"] = spacing_seconds
        seen["date_from"] = kw.get("date_from")
        return 42

    monkeypatch.setattr(scheduler, "poll_finnhub_news", fake_poll)
    result = runner.invoke(
        cli.app,
        [
            "ingest",
            "finnhub-news",
            "--universe-file",
            "tickers.txt",
            "--spacing-seconds",
            "0",
            "--date-from",
            "2025-07-16",
        ],
    )
    assert result.exit_code == 0
    assert "upserted 42 articles" in result.output
    assert seen == {"file": "tickers.txt", "spacing": 0.0, "date_from": "2025-07-16"}


def test_ingest_news_reports_error_cleanly(monkeypatch):
    """Missing key must exit 1 with a readable message, not a traceback."""
    from data_lake.ingestion.news import newsapi

    def boom(self, **kwargs):
        raise RuntimeError("NEWSAPI_KEY is not set (see .env.example)")

    monkeypatch.setattr(newsapi.NewsApiConnector, "fetch", boom)
    result = runner.invoke(cli.app, ["ingest", "news", "--query", "Nvidia"])
    assert result.exit_code == 1
    assert "NEWSAPI_KEY" in result.output


def test_ingest_news_flows_options_into_fetch(monkeypatch):
    from data_lake.ingestion.news import newsapi

    seen = {}

    def fake_fetch(self, **kwargs):
        seen.update(kwargs)
        return 5

    monkeypatch.setattr(newsapi.NewsApiConnector, "fetch", fake_fetch)
    result = runner.invoke(
        cli.app,
        [
            "ingest",
            "news",
            "--query",
            "Nvidia",
            "--symbol",
            "NVDA",
            "--date-from",
            "2026-06-20",
            "--date-to",
            "2026-07-15",
        ],
    )
    assert result.exit_code == 0
    assert "upserted 5 articles" in result.output
    assert seen == {
        "query": "Nvidia",
        "symbol": "NVDA",
        "date_from": "2026-06-20",
        "date_to": "2026-07-15",
    }


def test_ingest_news_empty_query_exits_nonzero(monkeypatch):
    from data_lake.ingestion.news import newsapi

    def boom(self, **kwargs):
        raise ValueError("query is required")

    monkeypatch.setattr(newsapi.NewsApiConnector, "fetch", boom)
    result = runner.invoke(cli.app, ["ingest", "news"])
    assert result.exit_code == 1
    assert "query is required" in result.output


def test_ingest_news_batch_uses_mapping_file(monkeypatch, tmp_path):
    import ibkr_trader.scheduler as scheduler

    mapping = tmp_path / "news.txt"
    mapping.write_text("AAPL,Apple Inc\nNVDA,Nvidia\n", encoding="utf-8")
    seen = {}

    def fake_poll(pairs, refresh_after_hours=0.0, max_requests=0):
        seen.update(pairs=pairs, refresh=refresh_after_hours, budget=max_requests)
        return 11

    monkeypatch.setattr(scheduler, "poll_newsapi_pairs", fake_poll)
    result = runner.invoke(cli.app, ["ingest", "news", "--mapping-file", str(mapping)])
    assert result.exit_code == 0
    assert "upserted 11 articles" in result.output
    assert seen["pairs"] == [("AAPL", "Apple Inc"), ("NVDA", "Nvidia")]
    assert seen["refresh"] == 12.0  # freshness skip on by default
    assert seen["budget"] == 90  # free tier is 100/day — leave headroom


def test_ingest_news_malformed_mapping_is_bad_parameter(tmp_path):
    mapping = tmp_path / "news.txt"
    mapping.write_text("AAPL Apple\n", encoding="utf-8")  # missing comma
    result = runner.invoke(cli.app, ["ingest", "news", "--mapping-file", str(mapping)])
    assert result.exit_code != 0
    assert "TICKER,search term" in _plain(result.output)


def test_ingest_prices_batch_is_alpha_vantage_only():
    result = runner.invoke(
        cli.app, ["ingest", "prices", "--universe-file", "tickers-av.txt", "--source", "fmp"]
    )
    assert result.exit_code == 2
    assert "alpha_vantage-only" in _plain(_all_output(result))


def test_ingest_prices_batch_flows_into_fetch_universe(monkeypatch, tmp_path):
    from data_lake.ingestion.market import alpha_vantage

    tickers = tmp_path / "t.txt"
    tickers.write_text("# comment\nnvda\nmsft\n", encoding="utf-8")
    seen = {}

    def fake_fetch_universe(symbols, refresh_after_days=0.0, max_requests=0):
        seen.update(symbols=symbols, refresh=refresh_after_days, budget=max_requests)
        return 200

    monkeypatch.setattr(alpha_vantage, "fetch_universe", fake_fetch_universe)
    result = runner.invoke(
        cli.app,
        [
            "ingest",
            "prices",
            "--universe-file",
            str(tickers),
            "--source",
            "alpha_vantage",
        ],
    )
    assert result.exit_code == 0
    assert "upserted 200 bars" in result.output
    assert seen["symbols"] == ["NVDA", "MSFT"]
    assert seen["refresh"] == 1.0  # same-day reruns are free by default
    assert seen["budget"] == 20  # free tier is ~25/day — leave headroom


def test_ingest_prices_date_from_refetches_from_that_day(monkeypatch):
    """The resume point is the newest stored day, so an older partial bar never heals on
    its own: `--date-from` re-reads a range and the upsert replaces what is there."""
    from data_lake.ingestion.market import yahoo

    seen = {}

    def fake_fetch(self, symbol="", **kwargs):
        seen.update(symbol=symbol, **kwargs)
        return 9

    monkeypatch.setattr(yahoo.YahooConnector, "__init__", lambda self: None)
    monkeypatch.setattr(yahoo.YahooConnector, "fetch", fake_fetch)
    result = runner.invoke(
        cli.app, ["ingest", "prices", "THC", "--source", "yahoo", "--date-from", "2026-09-28"]
    )
    assert result.exit_code == 0, _all_output(result)
    assert "upserted 9 bars" in result.output
    assert seen == {"symbol": "THC", "date_from": "2026-09-28"}


def test_ingest_prices_without_date_from_resumes_as_before(monkeypatch):
    from data_lake.ingestion.market import yahoo

    seen = {}
    monkeypatch.setattr(yahoo.YahooConnector, "__init__", lambda self: None)
    monkeypatch.setattr(
        yahoo.YahooConnector, "fetch", lambda self, **kwargs: seen.update(kwargs) or 1
    )
    result = runner.invoke(cli.app, ["ingest", "prices", "THC", "--source", "yahoo"])
    assert result.exit_code == 0, _all_output(result)
    assert seen == {"symbol": "THC"}


@pytest.mark.parametrize("source", ["alpha_vantage", "ibkr"])
def test_ingest_prices_date_from_is_refused_where_the_connector_ignores_it(source):
    """Those connectors take `**kwargs`, so a date would be swallowed and the run would
    look like a heal while re-reading nothing."""
    result = runner.invoke(
        cli.app, ["ingest", "prices", "THC", "--source", source, "--date-from", "2026-09-28"]
    )
    assert result.exit_code == 2
    assert "--date-from is fmp/yahoo-only" in _plain(_all_output(result))


def test_ingest_prices_date_from_must_be_a_date():
    result = runner.invoke(
        cli.app, ["ingest", "prices", "THC", "--source", "yahoo", "--date-from", "28/09/2026"]
    )
    assert result.exit_code == 2
    assert "YYYY-MM-DD" in _plain(_all_output(result))


def test_ingest_prices_requires_symbol_or_file():
    result = runner.invoke(cli.app, ["ingest", "prices"])
    assert result.exit_code != 0
    assert "SYMBOL or --universe-file" in _plain(_all_output(result))


def test_ingest_finnhub_news_requires_symbol_or_file():
    result = runner.invoke(cli.app, ["ingest", "finnhub-news"])
    assert result.exit_code != 0
    assert "SYMBOL or --universe-file" in _plain(result.output)


def test_ingest_trends_batch_uses_mapping_file(monkeypatch, tmp_path):
    import ibkr_trader.scheduler as scheduler

    mapping = tmp_path / "m.txt"
    mapping.write_text("AAPL,Apple\nNVDA,Nvidia\n", encoding="utf-8")
    seen = {}

    def fake_poll(pairs, geo="", timeframe="", refresh_after_days=None):
        seen.update(pairs=pairs, geo=geo, timeframe=timeframe, refresh=refresh_after_days)
        return 99

    monkeypatch.setattr(scheduler, "poll_trends_pairs", fake_poll)
    result = runner.invoke(cli.app, ["ingest", "trends", "--mapping-file", str(mapping)])
    assert result.exit_code == 0
    assert "upserted 99 trend points" in result.output
    assert seen["pairs"] == [("AAPL", "Apple"), ("NVDA", "Nvidia")]
    assert seen["timeframe"] == "today 5-y"  # batch default = 5y weekly backfill
    assert seen["refresh"] == 14.0  # freshness skip on by default


def test_ingest_trends_malformed_mapping_is_bad_parameter(tmp_path):
    mapping = tmp_path / "m.txt"
    mapping.write_text("AAPL Apple\n", encoding="utf-8")  # missing comma
    result = runner.invoke(cli.app, ["ingest", "trends", "--mapping-file", str(mapping)])
    assert result.exit_code != 0
    assert "TICKER,search term" in _plain(result.output)


# --- backtest compare (in-memory DB) ---------------------------------------------------


def _make_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _add_run(session: Session, strategy: str, sharpe: float) -> None:
    session.add(
        BacktestRun(
            strategy=strategy,
            params={
                "model_version": "3",
                "horizon": "12m",
                "universe": {"survivorship": "curated-current"},
            },
            start=datetime(2021, 8, 1, tzinfo=UTC),
            end=datetime(2025, 1, 1, tzinfo=UTC),
            metrics={"sharpe": sharpe, "max_drawdown": -0.15, "cagr": 0.11, "n_days": 850},
            created_at=datetime(2025, 1, 2, tzinfo=UTC),
        )
    )


def _patch_session(monkeypatch, session: Session) -> None:
    @contextmanager
    def fake_get_session():
        yield session

    monkeypatch.setattr("ibkr_trader.db.session.get_session", fake_get_session)


def _seed_check_data_bar(session: Session, close: float) -> None:
    from ibkr_trader.db.models import Instrument, PriceBar

    instrument = Instrument(symbol="AAA", exchange="TSX", currency="CAD")
    session.add(instrument)
    session.flush()
    session.add(
        PriceBar(
            instrument_id=instrument.id,
            ts=datetime.now(UTC) - timedelta(days=1),
            bar_size="1 day",
            source="yahoo",
            what_to_show="ADJUSTED_LAST",
            open=10.0,
            high=11.0,
            low=9.0,
            close=close,
            volume=100.0,
        )
    )
    session.commit()


def test_check_data_clean_sqlite_db_exits_zero(monkeypatch):
    session = _make_session()
    _seed_check_data_bar(session, 10.0)
    _patch_session(monkeypatch, session)

    result = runner.invoke(cli.app, ["check-data", "--symbols", "AAA"])

    assert result.exit_code == 0
    assert "AAA: ok (1 rows)" in result.output
    assert "OK: 1 recent price rows passed" in result.output


def test_check_data_bad_sqlite_row_exits_nonzero_and_identifies_row(monkeypatch):
    session = _make_session()
    _seed_check_data_bar(session, -1.0)
    _patch_session(monkeypatch, session)

    result = runner.invoke(cli.app, ["check-data", "--symbols", "AAA"])
    output = _all_output(result)

    assert result.exit_code == 1
    assert "AAA: data-quality violations" in output
    assert "row 0: close failed close_positive" in output
    assert "value=-1.0" in output


def test_backtest_compare_empty_db(monkeypatch):
    _patch_session(monkeypatch, _make_session())
    result = runner.invoke(cli.app, ["backtest", "compare"])
    assert result.exit_code == 0
    assert "no backtest runs found" in result.output


def test_backtest_compare_renders_leaderboard(monkeypatch):
    session = _make_session()
    _add_run(session, "ml_lt", sharpe=1.234)
    _add_run(session, "momentum_lt", sharpe=0.5)
    session.commit()
    _patch_session(monkeypatch, session)

    result = runner.invoke(cli.app, ["backtest", "compare"])

    assert result.exit_code == 0
    assert "ranked by sharpe (desc), 2 run(s)" in result.output
    assert "1.234" in result.output  # metric cells use 3 decimal places
    assert result.output.index("ml_lt") < result.output.index("momentum_lt")
    assert "curated-current universes are survivorship-biased" in result.output
    assert "Compare strategies only on the identical universe" in result.output


# --- formatters -------------------------------------------------------------------------


def _fake_result(metrics: dict) -> SimpleNamespace:
    return SimpleNamespace(
        strategy="ml_lt",
        start=datetime(2021, 8, 1, tzinfo=UTC),
        end=datetime(2025, 1, 1, tzinfo=UTC),
        params={
            "benchmark": "XEQT",
            "universe": {"survivorship": "curated-current"},
        },
        metrics=metrics,
        trades=40,
        costs_cad=123.0,
        fx_cost_cad=45.0,
        tax_cad=67.0,
    )


def test_print_backtest_result_formats_key_figures(capsys):
    result = _fake_result(
        {
            "start_value_cad": 100_000.0,
            "end_value_cad": 131_000.0,
            "total_return": 0.31,
            "benchmark_end_value_cad": 120_000.0,
            "benchmark_total_return": 0.20,
            "excess_return": 0.11,
            "cagr": 0.083,
            "sharpe": 1.1,
            "sortino": 1.5,
            "max_drawdown": -0.12,
            "trades_per_year": 12.5,
        }
    )
    cli._print_backtest_result(result, "tfsa")
    out = capsys.readouterr().out
    assert "$100,000 → $131,000 CAD (+31.0%)" in out
    assert "Buy-and-hold XEQT" in out
    assert "excess +11.0%" in out
    assert "40 trades (12.5/yr)" in out
    assert "WARNING: curated-current universe is survivorship-biased" in out
    assert "absolute returns are upper bounds" in out


def test_print_backtest_result_omits_benchmark_when_absent(capsys):
    cli._print_backtest_result(_fake_result({"total_return": 0.1}), "rrsp")
    out = capsys.readouterr().out
    assert "Buy-and-hold" not in out
    assert "account=rrsp" in out


def test_print_train_summary_survives_minimal_metadata(capsys):
    cli._print_train_summary({})  # every key is optional — must not raise
    assert capsys.readouterr().out


def test_print_train_summary_prints_folds_and_overall_ic(capsys):
    metadata = {
        "model": "ml_lt",
        "version": "v3",
        "feature_set_version": 2,
        "created_at": "2026-01-15T10:00:00+00:00",
        "label": {"spec": "fwd_12m_excess"},
        "train_window": {
            "n_rows": 1000,
            "n_dates": 48,
            "dataset_dates": ["2015-01-31", "2024-12-31"],
        },
        "universe": {"n_symbols": 25, "sha256_16": "abcd1234"},
        "validation": {
            "scheme": "walk-forward",
            "purge_months": 12,
            "overall_ic": {
                "lgbm": {"mean": 0.05, "std": 0.1, "n_dates": 12},
                "ridge": {"mean": 0.07, "std": 0.08, "n_dates": 12},
            },
            "folds": [
                {
                    "fold_id": 1,
                    "train": ["2015-01-31", "2019-12-31"],
                    "test": ["2021-01-31", "2021-06-30"],
                    "ic": {
                        "lgbm": {"mean": 0.04, "std": 0.09, "n_dates": 6},
                        "ridge": None,  # a fold may miss a model — must render "-", not crash
                    },
                }
            ],
        },
        "lgbm_search": {
            "method": "optuna",
            "duration_seconds": 12.34,
            "completed_count": 17,
            "pruned_count": 3,
        },
        "note": "purged",
    }
    cli._print_train_summary(metadata)
    out = capsys.readouterr().out
    assert "ml_lt v3" in out
    assert "1000 rows" in out
    assert "overall ridge: +0.070 ±0.080 (12)" in out
    assert "parameter search: optuna · 12.3s · 17 completed / 3 pruned" in out
    # an artifact predating the survivorship stamp was trained on a curated list
    assert "WARNING: curated-current universe is survivorship-biased" in out
    assert "ipo cohort" not in out  # no cohort stamp, no cohort line


def test_print_train_summary_shows_point_in_time_coverage_and_censoring(capsys):
    cli._print_train_summary(
        {
            "label": {"censored_rows": 37},
            "universe": {
                "n_symbols": 700,
                "survivorship": "point-in-time",
                "coverage_ratio": 0.9312,
                "ipo_cohort": {"instruments": 412, "unpriced_listings": 9, "pending_listings": 0},
            },
        }
    )
    out = capsys.readouterr().out
    assert "universe: point-in-time · 93% of index member-days priced · 37 right-censored" in out
    assert "ipo cohort: 412 priced listing(s) · 9 no free source could price · 0 not priced" in out
    assert "WARNING" not in out


def test_print_train_summary_warns_while_ipo_listings_await_pricing(capsys):
    cohort = {"instruments": 300, "unpriced_listings": 9, "pending_listings": 240}
    universe = {"survivorship": "point-in-time", "coverage_ratio": 0.93, "ipo_cohort": cohort}
    cli._print_train_summary({"universe": universe})
    out = capsys.readouterr().out
    assert "240 not priced yet" in out
    assert "IPO cohort leans towards survivors" in out


# --- archive commands (local backend in tmp_path + in-memory DB) ------------------------


def _patch_archive_settings(monkeypatch, tmp_path) -> None:
    """Point the archive at a temp directory, through the real wiring.

    The archive lives in the ``data_lake`` package now and reads whatever settings object the
    CLI's root callback handed ``data_lake.configure``. So patching *this repo's*
    ``get_settings`` is both the honest seam and a test of ``lake.configure_lake`` itself —
    patching something inside the package would bypass the wiring these tests exist to cover.
    """
    _patch_settings(monkeypatch, archive_backend="local", archive_local_dir=str(tmp_path))


def _patch_settings(monkeypatch, **overrides) -> None:
    from ibkr_trader.config import Settings

    settings = Settings(_env_file=None, **overrides)
    monkeypatch.setattr("ibkr_trader.config.get_settings", lambda: settings)


def test_archive_commands_refuse_unconfigured_backend(monkeypatch):
    _patch_settings(monkeypatch, archive_backend="none")
    result = runner.invoke(cli.app, ["archive", "status"])
    assert result.exit_code == 1
    assert "no archive backend configured" in _all_output(result)


def test_archive_status_empty(monkeypatch, tmp_path):
    _patch_archive_settings(monkeypatch, tmp_path)
    result = runner.invoke(cli.app, ["archive", "status"])
    assert result.exit_code == 0
    assert "archive is empty" in result.output


def test_archive_catalog_empty_then_populated_and_rebuild(monkeypatch, tmp_path):
    pytest.importorskip("pyarrow")
    from ibkr_trader.db.models import Instrument, PriceBar

    _patch_archive_settings(monkeypatch, tmp_path)

    empty = runner.invoke(cli.app, ["archive", "catalog"])
    assert empty.exit_code == 0
    assert "catalog is empty" in empty.output

    session = _make_session()
    session.add(Instrument(id=1, symbol="AAPL", exchange="SMART", currency="USD"))
    session.add(
        PriceBar(
            instrument_id=1,
            ts=datetime(2020, 1, 15, 14, 30, tzinfo=UTC),
            bar_size="1 min",
            source="ibkr",
            what_to_show="TRADES",
            open=9.0,
            high=11.0,
            low=8.0,
            close=10.0,
            volume=100.0,
        )
    )
    session.commit()
    _patch_session(monkeypatch, session)
    assert runner.invoke(cli.app, ["archive", "bars", "--older-than-days", "365"]).exit_code == 0

    # status ignores the catalog manifest; catalog summarizes the dataset
    status = runner.invoke(cli.app, ["archive", "status"])
    assert "1 object(s)" in status.output

    listed = runner.invoke(cli.app, ["archive", "catalog"])
    assert listed.exit_code == 0
    assert "price_bars: 1 rows" in listed.output
    assert "key=symbol+exchange+currency+ts+bar_size+source+what_to_show" in listed.output

    rebuilt = runner.invoke(cli.app, ["archive", "catalog", "--rebuild"])
    assert rebuilt.exit_code == 0
    assert "price_bars: 1 rows" in rebuilt.output


def test_archive_bars_falls_back_to_the_configured_window(monkeypatch, tmp_path):
    """Omitting --older-than-days must use the same setting the `serve` job reads, so a manual
    drain and the scheduled run cannot apply different hot/cold boundaries."""
    pytest.importorskip("pyarrow")
    from ibkr_trader.db.models import Instrument, PriceBar

    session = _make_session()
    session.add(Instrument(id=1, symbol="AAPL", exchange="SMART", currency="USD"))
    # 120 days old: inside a 365-day window (would be left alone), outside a 90-day one.
    session.add(
        PriceBar(
            instrument_id=1,
            ts=datetime.now(UTC) - timedelta(days=120),
            bar_size="1 min",
            source="ibkr",
            what_to_show="TRADES",
            open=9.0,
            high=11.0,
            low=8.0,
            close=10.0,
            volume=100.0,
        )
    )
    session.commit()
    _patch_session(monkeypatch, session)
    _patch_settings(
        monkeypatch,
        archive_backend="local",
        archive_local_dir=str(tmp_path),
        archive_bars_older_than_days=90,
    )

    result = runner.invoke(cli.app, ["archive", "bars"])
    assert result.exit_code == 0
    assert "archived 1 bars → deleted 1 local rows" in result.output


def test_archive_bars_window_default_is_ninety_days():
    """The knob that actually bounds local disk. Raising it silently would undo the offload."""
    from ibkr_trader.config import Settings

    assert Settings(_env_file=None).archive_bars_older_than_days == 90


def test_archive_raw_falls_back_to_the_configured_grace(monkeypatch, tmp_path):
    """Omitting --min-age-days uses ARCHIVE_RAW_MIN_AGE_DAYS; a payload inside the grace
    period stays put."""
    pytest.importorskip("pyarrow")
    from ibkr_trader.db.models import NewsArticle

    session = _make_session()
    session.add(
        NewsArticle(
            source="finnhub",
            external_id="fresh-1",
            title="t",
            url="https://example.com/1",
            published_at=datetime.now(UTC) - timedelta(days=1),
            fetched_at=datetime.now(UTC) - timedelta(days=1),
            sentiment=0.5,
            raw={"a": 1},
        )
    )
    session.commit()
    _patch_session(monkeypatch, session)
    _patch_settings(
        monkeypatch,
        archive_backend="local",
        archive_local_dir=str(tmp_path),
        archive_raw_min_age_days=30,
    )

    result = runner.invoke(cli.app, ["archive", "raw"])
    assert result.exit_code == 0
    assert "archived 0 payloads" in result.output


def test_archive_bars_roundtrip_via_cli(monkeypatch, tmp_path):
    pytest.importorskip("pyarrow")
    from ibkr_trader.db.models import Instrument, PriceBar

    session = _make_session()
    session.add(Instrument(id=1, symbol="AAPL", exchange="SMART", currency="USD"))
    session.add(
        PriceBar(
            instrument_id=1,
            ts=datetime(2020, 1, 15, 14, 30, tzinfo=UTC),
            bar_size="1 min",
            source="ibkr",
            what_to_show="TRADES",
            open=9.0,
            high=11.0,
            low=8.0,
            close=10.0,
            volume=100.0,
        )
    )
    session.commit()
    _patch_session(monkeypatch, session)
    _patch_archive_settings(monkeypatch, tmp_path)

    result = runner.invoke(cli.app, ["archive", "bars", "--older-than-days", "365"])
    assert result.exit_code == 0
    assert "archived 1 bars → deleted 1 local rows" in result.output
    assert (tmp_path / "price_bars/bar_size=1_min/2020-01.parquet").is_file()

    status = runner.invoke(cli.app, ["archive", "status"])
    assert status.exit_code == 0
    assert "1 object(s)" in status.output

    restore = runner.invoke(
        cli.app, ["archive", "restore-bars", "--start", "2020-01-01", "--end", "2020-12-31"]
    )
    assert restore.exit_code == 0
    assert "restored 1 bars" in restore.output


def test_archive_raw_roundtrip_via_cli(monkeypatch, tmp_path):
    pytest.importorskip("pyarrow")
    from ibkr_trader.db.models import NewsArticle

    session = _make_session()
    session.add(
        NewsArticle(
            source="finnhub",
            external_id="n1",
            published_at=datetime(2020, 3, 2, tzinfo=UTC),
            title="t",
            sentiment=0.5,
            raw={"category": "company"},
            fetched_at=datetime(2020, 3, 2, tzinfo=UTC),
        )
    )
    session.commit()
    _patch_session(monkeypatch, session)
    _patch_archive_settings(monkeypatch, tmp_path)

    result = runner.invoke(cli.app, ["archive", "raw"])
    assert result.exit_code == 0
    assert "archived 1 payloads → NULLed 1 local" in result.output

    restore = runner.invoke(
        cli.app, ["archive", "restore-raw", "--start", "2020-03-01", "--end", "2020-03-31"]
    )
    assert restore.exit_code == 0
    assert "news_articles: refilled 1 payloads" in restore.output


def test_archive_restore_bars_rejects_bad_date(monkeypatch, tmp_path):
    _patch_archive_settings(monkeypatch, tmp_path)
    result = runner.invoke(
        cli.app, ["archive", "restore-bars", "--start", "not-a-date", "--end", "2020-12-31"]
    )
    assert result.exit_code != 0
    assert "--start must be YYYY-MM-DD" in _plain(_all_output(result))


# --- sentiment model management --------------------------------------------------------


class _FakeFinbertScorer:
    model_name = "finbert"

    def score_many(self, texts, *, batch_size):
        return [0.4] * len(texts)


def _add_sentiment_articles(session: Session, count: int) -> None:
    from ibkr_trader.db.models import NewsArticle

    now = datetime.now(UTC)
    session.add_all(
        [
            NewsArticle(
                source="finnhub",
                external_id=f"sentiment-{index}",
                published_at=now,
                title=f"headline {index}",
                sentiment=0.1,
                sentiment_model="vader",
                fetched_at=now,
            )
            for index in range(count)
        ]
    )
    session.commit()


def test_sentiment_download_cli_invokes_explicit_download(monkeypatch):
    from ibkr_trader.signals import finbert

    called = []
    monkeypatch.setattr(finbert, "download_model", lambda: called.append(True))
    result = runner.invoke(cli.app, ["sentiment", "download"])

    assert result.exit_code == 0
    assert "FinBERT model cached and ready" in result.output
    assert called == [True]


def test_sentiment_rescore_cli_rejects_unknown_model():
    result = runner.invoke(cli.app, ["sentiment", "rescore", "--model", "unknown"])
    assert result.exit_code == 2
    assert "must be vader or finbert" in _plain(_all_output(result))


def test_sentiment_rescore_cli_is_idempotent(monkeypatch):
    from ibkr_trader.db.models import NewsArticle
    from ibkr_trader.signals import sentiment as sentiment_module

    session = _make_session()
    _add_sentiment_articles(session, 2)
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(sentiment_module, "scorer_for_model", lambda model: _FakeFinbertScorer())

    first = runner.invoke(cli.app, ["sentiment", "rescore", "--model", "finbert"])
    second = runner.invoke(cli.app, ["sentiment", "rescore", "--model", "finbert"])

    assert first.exit_code == 0
    assert "rescored 2 rows with finbert" in first.output
    assert second.exit_code == 0
    assert "rescored 0 rows with finbert" in second.output
    assert session.query(NewsArticle).filter_by(sentiment_model="finbert").count() == 2


def test_sentiment_rescore_cli_respects_global_limit(monkeypatch):
    from ibkr_trader.db.models import NewsArticle
    from ibkr_trader.signals import sentiment as sentiment_module

    session = _make_session()
    _add_sentiment_articles(session, 3)
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(sentiment_module, "scorer_for_model", lambda model: _FakeFinbertScorer())

    result = runner.invoke(cli.app, ["sentiment", "rescore", "--model", "finbert", "--limit", "2"])

    assert result.exit_code == 0
    assert "rescored 2 rows with finbert" in result.output
    assert session.query(NewsArticle).filter_by(sentiment_model="finbert").count() == 2
    assert session.query(NewsArticle).filter_by(sentiment_model="vader").count() == 1


def test_ingest_fx_source_yahoo_uses_yahoo_connector(monkeypatch):
    from data_lake.ingestion.market import yahoo_fx

    seen = {}

    def fake_fetch(self, pair="", date_from="", date_to="", **kwargs):
        seen["pair"] = pair
        seen["date_from"] = date_from
        return 4200

    monkeypatch.setattr(yahoo_fx.YahooFxConnector, "fetch", fake_fetch)
    result = runner.invoke(cli.app, ["ingest", "fx", "--source", "yahoo", "--pair", "usdcad"])

    assert result.exit_code == 0
    assert "upserted 4200 FX bars for USDCAD" in result.output
    assert seen == {"pair": "usdcad", "date_from": ""}


def test_ingest_fx_default_source_is_fmp(monkeypatch):
    from data_lake.ingestion.market import fmp_fx

    monkeypatch.setattr(fmp_fx.FmpFxConnector, "fetch", lambda self, **kw: 3)
    result = runner.invoke(cli.app, ["ingest", "fx"])

    assert result.exit_code == 0
    assert "upserted 3 FX bars for USDCAD" in result.output


def test_ingest_fx_unknown_source_is_refused():
    result = runner.invoke(cli.app, ["ingest", "fx", "--source", "boc"])
    assert result.exit_code != 0
    assert "unknown source" in result.output


def test_report_refuses_without_plotly(monkeypatch):
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: None if name == "plotly" else real_find_spec(name),
    )
    result = runner.invoke(cli.app, ["report"])
    assert result.exit_code == 1
    assert "uv sync --extra report" in _all_output(result)


def test_report_writes_html_file(monkeypatch, tmp_path):
    pytest.importorskip("plotly")
    _patch_session(monkeypatch, _make_session())
    # build_report_from_db is imported lazily inside the command; patch it at the source module.
    from ibkr_trader.dashboard import report as report_mod

    monkeypatch.setattr(report_mod, "build_report_from_db", lambda session, **kw: "<html>ok</html>")

    out = tmp_path / "r.html"
    result = runner.invoke(cli.app, ["report", "--output", str(out), "--no-open"])

    assert result.exit_code == 0, _all_output(result)
    assert out.read_text(encoding="utf-8") == "<html>ok</html>"
    assert f"wrote {out}" in result.output


# --- ui ---------------------------------------------------------------------------------


def test_ui_refuses_without_the_ui_extra(monkeypatch):
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: None if name == "fastapi" else real_find_spec(name),
    )
    result = runner.invoke(cli.app, ["ui", "--no-open"])
    assert result.exit_code == 1
    assert "uv sync --extra ui" in _all_output(result)


class _FakeServer:
    """Stands in for uvicorn.Server: records its config, serves nothing."""

    instances: list["_FakeServer"] = []

    def __init__(self, config):
        self.config = config
        self.should_exit = False
        _FakeServer.instances.append(self)

    def run(self):
        pass


@pytest.fixture
def fake_uvicorn(monkeypatch):
    pytest.importorskip("fastapi")
    import uvicorn

    _FakeServer.instances = []
    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    return _FakeServer.instances


@pytest.mark.parametrize(("args", "port"), [([], 8001), (["--port", "8123"], 8123)])
def test_ui_serves_on_loopback_only(monkeypatch, fake_uvicorn, args, port):
    from ibkr_trader.config import get_settings

    monkeypatch.setattr(get_settings(), "ui_port", 8001)  # whatever this machine's .env says

    result = runner.invoke(cli.app, ["ui", "--no-open", *args])

    assert result.exit_code == 0, _all_output(result)
    (server,) = fake_uvicorn
    assert server.config.host == "127.0.0.1"
    assert server.config.port == port
    assert f"http://127.0.0.1:{port}/" in result.output


def test_ui_stops_itself_when_its_launcher_is_gone(monkeypatch, fake_uvicorn):
    from ibkr_trader.web import lifetime

    watched = []
    monkeypatch.setattr(
        lifetime, "watch_process", lambda pid, on_exit: watched.append(pid) or on_exit()
    )

    result = runner.invoke(cli.app, ["ui", "--no-open", "--exit-with-pid", "4242"])

    assert result.exit_code == 0, _all_output(result)
    assert watched == [4242]
    assert fake_uvicorn[0].should_exit is True


def test_ui_watches_nothing_without_a_launcher_pid(monkeypatch, fake_uvicorn):
    from ibkr_trader.web import lifetime

    monkeypatch.setattr(lifetime, "watch_process", pytest.fail)
    assert runner.invoke(cli.app, ["ui", "--no-open"]).exit_code == 0


def test_ui_called_directly_opens_the_browser_once_serving(monkeypatch, fake_uvicorn):
    import threading

    timers = []

    class FakeTimer:
        def __init__(self, delay, fn, args):
            timers.append((fn, args))

        def start(self):
            pass

    monkeypatch.setattr(threading, "Timer", FakeTimer)

    cli.ui(port=8124, open_browser=True, exit_with_pid=None)

    assert timers[0][1] == ["http://127.0.0.1:8124/"]


# --- health -----------------------------------------------------------------------------
# `serve` swallows job failures by design; this command is the only thing that reports them.


def _health_artifact(tmp_path, jobs):
    from ibkr_trader import job_health

    job_health.reset()
    for name, spec in jobs.items():
        job_health.record_schedule(name, spec["interval"])
        if spec.get("error"):
            job_health.record_failure(name, RuntimeError(spec["error"]))
        elif spec.get("ok"):
            job_health.record_success(name, spec.get("result"))
    target = tmp_path / "health.json"
    job_health.write_artifact(target)
    job_health.reset()
    return target


def test_health_reports_all_green(tmp_path):
    artifact = _health_artifact(
        tmp_path, {"prices": {"interval": 86400, "ok": True, "result": 809}}
    )
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 0, _all_output(result)
    assert "all jobs healthy" in result.output
    assert "809" in result.output
    # Timestamps in the table are rendered to the second so they fit their column instead of
    # running into the next one (a full ISO stamp is 32 chars and used to overflow). The
    # artifact header above the table still prints the full stamp.
    row = next(line for line in result.output.splitlines() if line.startswith("prices"))
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+\d{4}-\d{2}-\d{2} ", row)
    assert "+00:00" not in row


def test_health_exits_nonzero_when_a_job_is_failing(tmp_path):
    artifact = _health_artifact(
        tmp_path,
        {
            "prices": {"interval": 86400, "ok": True},
            "reddit": {"interval": 1800, "error": "REDDIT_CLIENT_ID/SECRET not set"},
        },
    )
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 1
    assert "failing" in result.output
    assert "reddit" in _all_output(result)


def test_health_says_a_failing_jobs_error_in_full_below_the_table(tmp_path):
    """The table's column cuts an error at 70 characters, which cut the unreachable host
    off `social`'s EndpointConnectionError; the line under the table carries all of it."""
    said = (
        "EndpointConnectionError: Could not connect to the endpoint URL: "
        '"http://100.76.121.58:9000/raw/social"'
    )
    artifact = _health_artifact(
        tmp_path,
        {
            "prices": {"interval": 86400, "ok": True},
            "social": {"interval": 1800, "error": said},
        },
    )
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 1
    assert f"social error: RuntimeError: {said}" in result.output
    assert "prices error" not in result.output


def test_health_table_repeats_only_an_unhealthy_unignored_jobs_error():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    failing = {"last_error": "Boom: " + "x" * 100, "failures": 1, "runs": 1}
    jobs = {"a": dict(failing), "b": dict(failing)}
    lines, unhealthy = cli._health_table(jobs, {"b"}, now)
    assert unhealthy == ["a"]
    assert lines[-1] == f"a error: Boom: {'x' * 100}"
    assert not any(line.startswith("b error:") for line in lines)


def test_health_stamp_fits_the_column():
    assert cli._health_stamp(None) == "never"
    assert cli._health_stamp("2026-08-04T22:28:45.608831+00:00") == "2026-08-04 22:28:45"
    assert cli._health_stamp("not a stamp at all, too long") == "not a stamp at all,"


def test_health_ignore_excludes_a_known_broken_job_from_the_exit_code(tmp_path):
    """Reddit is awaiting API credentials; it must not mask the health of everything else."""
    artifact = _health_artifact(
        tmp_path,
        {
            "prices": {"interval": 86400, "ok": True},
            "reddit": {"interval": 1800, "error": "REDDIT_CLIENT_ID/SECRET not set"},
        },
    )
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact), "--ignore", "reddit"])

    assert result.exit_code == 0, _all_output(result)
    assert "(ignored)" in result.output
    # the marker must not run into the next column (it did, at the original width)
    assert "(ignored)never" not in result.output


def test_health_shows_a_job_that_succeeds_without_ingesting(tmp_path):
    """The finnhub-news case: green on every run, two weeks since it last stored a row."""
    from ibkr_trader import job_health

    job_health.reset()
    job_health.record_schedule("finnhub_news", 21600)
    job_health.record_success("finnhub_news", 0)
    artifact = tmp_path / "health.json"
    job_health.write_artifact(artifact)
    job_health.reset()

    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 0  # succeeding is not a failure; it is still worth seeing
    assert "last wrote" in result.output
    assert "never" in result.output


def test_health_flags_a_job_that_never_ran(tmp_path):
    import json
    from datetime import UTC, datetime, timedelta

    artifact = _health_artifact(tmp_path, {"newsapi": {"interval": 43200}})
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    overdue = datetime.now(UTC) - timedelta(days=3)
    payload["jobs"]["newsapi"]["scheduled_since"] = overdue.isoformat()
    artifact.write_text(json.dumps(payload), encoding="utf-8")
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 1
    assert "never-run" in result.output


def test_health_passes_a_job_that_has_not_been_due_yet(tmp_path):
    """A daily job a few hours after `serve` started has had no chance to run; failing the
    check on it is what sent devkit's fix pass at ibkr_trader on 2026-10-03."""
    artifact = _health_artifact(
        tmp_path,
        {"prices": {"interval": 86400, "ok": True}, "archive_bars": {"interval": 86400}},
    )
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact)])

    assert result.exit_code == 0, _all_output(result)
    assert "pending" in result.output


def test_health_reports_a_missing_artifact_clearly(tmp_path):
    result = runner.invoke(cli.app, ["health", "--artifact", str(tmp_path / "absent.json")])

    assert result.exit_code == 1
    assert "cannot read the health artifact" in _all_output(result)


def test_health_json_output_is_machine_readable(tmp_path):
    import json

    artifact = _health_artifact(tmp_path, {"prices": {"interval": 86400, "ok": True}})
    result = runner.invoke(cli.app, ["health", "--artifact", str(artifact), "--json"])

    assert result.exit_code == 0, _all_output(result)
    assert json.loads(result.output)["jobs"]["prices"]["last_success"]


# --- ingest ipo ----------------------------------------------------------------------


def _patch_ipo_connectors(monkeypatch, calendar, filings):
    from data_lake.ingestion.market import finnhub_ipo, sec_edgar

    monkeypatch.setattr(finnhub_ipo.FinnhubIpoCalendarConnector, "fetch", calendar)
    monkeypatch.setattr(sec_edgar.EdgarRegistrationConnector, "fetch", filings)


def test_ipo_ingest_command_is_wired_under_ingest():
    commands = {c.name: c.callback for c in cli.ingest_app.registered_commands}
    assert commands["ipo"] is cli.ingest_ipo


def test_ingest_ipo_runs_both_sources_and_passes_since(monkeypatch):
    seen = []
    _patch_ipo_connectors(
        monkeypatch, lambda self: 4, lambda self, since=None: seen.append(since) or 9
    )
    result = runner.invoke(cli.app, ["ingest", "ipo", "--since", "2026-09-01"])
    assert result.exit_code == 0, _all_output(result)
    assert "upserted 4 deals" in result.output and "upserted 9 filings" in result.output
    assert seen == ["2026-09-01"]


def test_ingest_ipo_without_since_lets_the_connector_resume(monkeypatch):
    seen = []
    _patch_ipo_connectors(monkeypatch, lambda self: 0, lambda self, since=None: seen.append(since))
    assert runner.invoke(cli.app, ["ingest", "ipo"]).exit_code == 0
    assert seen == [None]


def test_ingest_ipo_calendar_from_seeds_the_deal_history_through_today(monkeypatch):
    windows = []

    def calendar(self, date_from="", date_to=""):
        windows.append((date_from, date_to))
        return 6671

    _patch_ipo_connectors(monkeypatch, calendar, lambda self, since=None: 0)
    result = runner.invoke(cli.app, ["ingest", "ipo", "--calendar-from", "2013-01-01"])
    assert result.exit_code == 0, _all_output(result)
    assert windows == [("2013-01-01", date.today().isoformat())]
    assert "upserted 6671 deals" in result.output
    assert runner.invoke(cli.app, ["ingest", "ipo"]).exit_code == 0
    assert windows[-1] == ("", "")  # no flag: the connector's own rolling window


def test_ingest_ipo_runs_edgar_even_when_the_calendar_fails(monkeypatch):
    def no_key(self):
        raise RuntimeError("FINNHUB_KEY is not set")

    _patch_ipo_connectors(monkeypatch, no_key, lambda self, since=None: 2)
    result = runner.invoke(cli.app, ["ingest", "ipo"])
    assert result.exit_code == 1
    output = _all_output(result)
    assert "FINNHUB_KEY is not set" in output and "upserted 2 filings" in output


def test_ingest_ipo_fails_on_a_missing_user_agent(monkeypatch):
    def no_agent(self, since=None):
        raise RuntimeError("SEC_USER_AGENT is not set")

    _patch_ipo_connectors(monkeypatch, lambda self: 1, no_agent)
    result = runner.invoke(cli.app, ["ingest", "ipo"])
    assert result.exit_code == 1
    assert "SEC_USER_AGENT is not set" in _all_output(result)


# --- ingest index-membership / index-prices ------------------------------------------


# --- events / ingest macro / earnings-calendar / buybacks ----------------------------


def _events_session(monkeypatch):
    """Point `events` at an in-memory database holding one FOMC meeting 5 days out."""
    from ibkr_trader.db import session as session_mod
    from ibkr_trader.db.models import EconomicEvent

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    today = datetime.now(UTC).date()
    with factory() as session:
        session.add(
            EconomicEvent(
                source="federalreserve",
                external_id="fomc:x",
                kind="fomc_meeting",
                name="FOMC meeting",
                country="US",
                event_date=today + timedelta(days=5),
                raw={"sep": True},
                first_seen_at=datetime.now(UTC),
                fetched_at=datetime.now(UTC),
            )
        )
        session.commit()

    @contextmanager
    def fake_session():
        with factory() as session:
            yield session

    monkeypatch.setattr(session_mod, "get_session", fake_session)
    return today


def test_events_lists_the_window(monkeypatch):
    today = _events_session(monkeypatch)
    result = runner.invoke(cli.app, ["events", "--days", "7"])
    assert result.exit_code == 0, _all_output(result)
    day = (today + timedelta(days=5)).isoformat()
    assert f"{day}  fomc_meeting  US  FOMC meeting (with projections)" in result.output


def test_events_outside_the_window_says_so(monkeypatch):
    _events_session(monkeypatch)
    result = runner.invoke(cli.app, ["events", "--days", "2"])
    assert result.exit_code == 0
    assert "no events stored" in result.output


def test_events_rejects_an_unknown_kind(monkeypatch):
    _events_session(monkeypatch)
    result = runner.invoke(cli.app, ["events", "--kind", "earnigns"])
    assert result.exit_code == 2
    assert "earnigns" in _all_output(result)


def test_events_command_is_wired_at_the_top_level():
    commands = {c.name: c.callback for c in cli.app.registered_commands}
    assert commands["events"] is cli.events_command


def test_event_ingest_commands_are_wired_under_ingest():
    commands = {c.name: c.callback for c in cli.ingest_app.registered_commands}
    assert commands["macro"] is cli.ingest_macro
    assert commands["earnings-calendar"] is cli.ingest_earnings_calendar
    assert commands["buybacks"] is cli.ingest_buybacks


def test_ingest_macro_prints_the_summary_and_fails_on_any_source(monkeypatch):
    from ibkr_trader import scheduler

    monkeypatch.setattr(scheduler, "run_macro", lambda settings: {"fomc": 16, "boc_rate": 4})
    result = runner.invoke(cli.app, ["ingest", "macro"])
    assert result.exit_code == 0, _all_output(result)
    assert "fomc 16, boc_rate 4" in result.output

    def no_key(settings):
        raise RuntimeError("FRED_API_KEY is not set")

    monkeypatch.setattr(scheduler, "run_macro", no_key)
    result = runner.invoke(cli.app, ["ingest", "macro"])
    assert result.exit_code == 1
    assert "FRED_API_KEY is not set" in _all_output(result)


def test_ingest_earnings_calendar_reports_the_count(monkeypatch):
    from ibkr_trader import scheduler

    monkeypatch.setattr(scheduler, "poll_earnings_calendar", lambda settings: 42)
    result = runner.invoke(cli.app, ["ingest", "earnings-calendar"])
    assert result.exit_code == 0, _all_output(result)
    assert "upserted 42 earnings events" in result.output


def test_ingest_buybacks_defaults_to_the_tracked_sweep_or_takes_symbols(monkeypatch):
    from data_lake.ingestion.market.sec_xbrl import SecFactsConnector

    from ibkr_trader import scheduler

    monkeypatch.setattr(scheduler, "poll_buybacks", lambda: 7)
    result = runner.invoke(cli.app, ["ingest", "buybacks"])
    assert result.exit_code == 0 and "upserted 7 SEC facts" in result.output

    seen = {}
    monkeypatch.setattr(SecFactsConnector, "fetch", lambda self, **kw: seen.update(kw) or 3)
    result = runner.invoke(cli.app, ["ingest", "buybacks", "--symbols", "aapl, msft"])
    assert result.exit_code == 0, _all_output(result)
    assert seen == {"symbols": ["AAPL", "MSFT"]}

    def no_agent(self, **kw):
        raise RuntimeError("SEC_USER_AGENT is not set")

    monkeypatch.setattr(SecFactsConnector, "fetch", no_agent)
    result = runner.invoke(cli.app, ["ingest", "buybacks", "--symbols", "AAPL"])
    assert result.exit_code == 1 and "SEC_USER_AGENT" in _all_output(result)


def test_index_ingest_commands_are_wired_under_ingest():
    commands = {c.name: c.callback for c in cli.ingest_app.registered_commands}
    assert commands["index-membership"] is cli.ingest_index_membership
    assert commands["index-prices"] is cli.ingest_index_prices
    assert commands["ipo-prices"] is cli.ingest_ipo_prices


def test_ingest_ipo_prices_flows_the_yahoo_cap_and_notes_a_missing_key(monkeypatch):
    from ibkr_trader import config, scheduler

    seen = {}

    def fake_poll(settings):
        seen["max_yahoo"] = settings.ipo_prices_max_yahoo
        return {"yahoo": 12, "excluded": 4, "listed_from_ipo": 12}

    monkeypatch.setattr(scheduler, "poll_ipo_prices", fake_poll)
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(tiingo_api_key=""))
    result = runner.invoke(cli.app, ["ingest", "ipo-prices", "--max-yahoo", "25"])
    assert result.exit_code == 0, _all_output(result)
    assert seen["max_yahoo"] == 25
    assert "yahoo 12, excluded 4, listed_from_ipo 12" in result.output
    assert "delisted IPOs stay unpriced" in result.output


def test_ingest_ipo_prices_systemic_failure_exits_nonzero(monkeypatch):
    from ibkr_trader import config, scheduler

    def outage(settings):
        raise RuntimeError("every attempted listing failed")

    monkeypatch.setattr(scheduler, "poll_ipo_prices", outage)
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(tiingo_api_key="k"))
    result = runner.invoke(cli.app, ["ingest", "ipo-prices"])
    assert result.exit_code == 1
    assert "every attempted listing failed" in _all_output(result)


def test_ingest_index_membership_reports_the_span_count(monkeypatch):
    from ibkr_trader import scheduler

    monkeypatch.setattr(scheduler, "poll_index_membership", lambda: 866)
    result = runner.invoke(cli.app, ["ingest", "index-membership"])
    assert result.exit_code == 0, _all_output(result)
    assert "866 S&P 500 membership spans" in result.output


def test_ingest_index_membership_reports_a_refusal_cleanly(monkeypatch):
    from ibkr_trader import scheduler

    def refuse():
        raise ValueError("refusing to wipe the table")

    monkeypatch.setattr(scheduler, "poll_index_membership", refuse)
    result = runner.invoke(cli.app, ["ingest", "index-membership"])
    assert result.exit_code == 1
    assert "refusing to wipe" in _all_output(result)


def test_ingest_index_prices_flows_the_yahoo_cap_and_notes_a_missing_key(monkeypatch):
    from ibkr_trader import config, scheduler

    seen = {}

    def fake_poll(settings):
        seen["max_yahoo"] = settings.index_prices_max_yahoo
        return {"yahoo": 5, "unpriced": 2}

    monkeypatch.setattr(scheduler, "poll_index_prices", fake_poll)
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(tiingo_api_key=""))
    result = runner.invoke(cli.app, ["ingest", "index-prices", "--max-yahoo", "9"])
    assert result.exit_code == 0, _all_output(result)
    assert seen["max_yahoo"] == 9
    assert "yahoo 5, unpriced 2" in result.output
    assert "TIINGO_API_KEY is unset" in result.output


def test_ingest_index_prices_systemic_failure_exits_nonzero(monkeypatch):
    from ibkr_trader import config, scheduler

    def outage(settings):
        raise RuntimeError("every attempted span failed")

    monkeypatch.setattr(scheduler, "poll_index_prices", outage)
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(tiingo_api_key="k"))
    result = runner.invoke(cli.app, ["ingest", "index-prices"])
    assert result.exit_code == 1
    assert "every attempted span failed" in _all_output(result)


# --- notify-test ----------------------------------------------------------------------------


def test_notify_test_refuses_without_a_topic(monkeypatch):
    _patch_settings(monkeypatch, ntfy_topic="")
    result = runner.invoke(cli.app, ["notify-test"])
    assert result.exit_code == 1
    assert "NTFY_TOPIC is not set" in _all_output(result)


def test_notify_test_sends_one_push_to_the_configured_topic(monkeypatch):
    from ibkr_trader import gateway_watch

    _patch_settings(monkeypatch, ntfy_topic="topic-x", ntfy_server="https://example.test")
    sent = []
    monkeypatch.setattr(
        gateway_watch,
        "send_ntfy",
        lambda server, topic, title, message, priority: sent.append((server, topic)) or True,
    )
    result = runner.invoke(cli.app, ["notify-test"])
    assert result.exit_code == 0, _all_output(result)
    assert sent == [("https://example.test", "topic-x")]
    assert "check your phone" in result.output


def test_notify_test_reports_a_send_failure(monkeypatch):
    from ibkr_trader import gateway_watch

    _patch_settings(monkeypatch, ntfy_topic="topic-x")
    monkeypatch.setattr(gateway_watch, "send_ntfy", lambda *args, **kwargs: False)
    result = runner.invoke(cli.app, ["notify-test"])
    assert result.exit_code == 1
    assert "could not reach" in _all_output(result)


def test_notify_test_sends_at_default_priority_not_the_alert_one(monkeypatch, capsys):
    from ibkr_trader import gateway_watch

    _patch_settings(monkeypatch, ntfy_topic="topic-x")
    priorities = []
    monkeypatch.setattr(
        gateway_watch,
        "send_ntfy",
        lambda *args, priority: priorities.append(priority) or True,
    )
    cli.notify_test()
    assert priorities == ["default"]
    assert "check your phone" in capsys.readouterr().out


def _patch_job_catalog(monkeypatch, jobs):
    from ibkr_trader import scheduler

    monkeypatch.setattr(scheduler, "job_catalog", lambda settings=None: jobs)


def test_run_job_without_a_label_lists_the_jobs(monkeypatch, capsys):
    _patch_job_catalog(monkeypatch, {"prices": lambda: 1, "macro": lambda: 2})
    cli.run_job("")
    assert capsys.readouterr().out.split() == ["macro", "prices"]


def test_run_job_runs_the_named_job_once_and_prints_its_result(monkeypatch, capsys):
    calls = []
    _patch_job_catalog(monkeypatch, {"prices": lambda: calls.append(1) or 42})
    cli.run_job("prices")
    assert calls == [1]
    assert "prices: 42" in capsys.readouterr().out


def test_run_job_refuses_an_unknown_label_and_names_the_known_ones(monkeypatch):
    _patch_job_catalog(monkeypatch, {"prices": lambda: 1})
    with pytest.raises(typer.BadParameter, match="no job 'nope'; one of: prices"):
        cli.run_job("nope")


def test_run_job_lets_a_failing_job_raise_instead_of_swallowing_it(monkeypatch):
    def boom():
        raise RuntimeError("provider down")

    _patch_job_catalog(monkeypatch, {"prices": boom})
    result = runner.invoke(cli.app, ["run-job", "prices"])
    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)

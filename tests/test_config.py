import pytest

from ibkr_trader.accounts import AccountType
from ibkr_trader.config import Settings


def test_sentiment_defaults_to_vader_and_accepts_finbert():
    assert Settings(_env_file=None).sentiment_model == "vader"
    assert Settings(sentiment_model="finbert", _env_file=None).sentiment_model == "finbert"


def test_account_specific_environment_variables_are_loaded(monkeypatch):
    monkeypatch.setenv("IBKR_PAPER_ACCOUNT", "DU1234567")
    monkeypatch.setenv("IBKR_MARGIN_ACCOUNT", "U-MARGIN")
    monkeypatch.setenv("IBKR_RRSP_ACCOUNT", "U-RRSP")
    monkeypatch.setenv("IBKR_TFSA_ACCOUNT", "U-TFSA")
    monkeypatch.setenv("IBKR_FHSA_ACCOUNT", "U-FHSA")

    settings = Settings(_env_file=None)

    assert settings.ibkr_execution_account("tfsa") == "DU1234567"
    assert settings.configured_live_accounts() == {
        AccountType.NONREG: "U-MARGIN",
        AccountType.RRSP: "U-RRSP",
        AccountType.TFSA: "U-TFSA",
        AccountType.FHSA: "U-FHSA",
    }


def test_funded_accounts_map_to_logical_account_types_without_authorizing_execution():
    settings = Settings(
        ibkr_margin_account="U-MARGIN",
        ibkr_rrsp_account="U-RRSP",
        ibkr_tfsa_account="U-TFSA",
        ibkr_fhsa_account="U-FHSA",
        _env_file=None,
    )

    assert settings.configured_live_account_for(AccountType.NONREG) == "U-MARGIN"
    assert settings.configured_live_account_for("rrsp") == "U-RRSP"
    assert settings.configured_live_account_for("tfsa") == "U-TFSA"
    assert settings.configured_live_account_for("fhsa") == "U-FHSA"


def test_missing_funded_account_has_specific_configuration_error():
    settings = Settings(_env_file=None)

    with pytest.raises(RuntimeError, match="IBKR_RRSP_ACCOUNT is not configured"):
        settings.configured_live_account_for("rrsp")


def test_duplicate_funded_account_ids_are_rejected():
    settings = Settings(
        ibkr_margin_account="U-SAME",
        ibkr_tfsa_account="U-SAME",
        _env_file=None,
    )

    with pytest.raises(RuntimeError, match="must be unique"):
        settings.configured_live_accounts()


@pytest.mark.parametrize("logical_account", ["nonreg", "rrsp", "tfsa", "fhsa"])
def test_paper_execution_always_uses_separate_du_account(logical_account):
    settings = Settings(
        environment="paper",
        ibkr_paper_account="DU1234567",
        ibkr_margin_account="U-MARGIN",
        ibkr_rrsp_account="U-RRSP",
        ibkr_tfsa_account="U-TFSA",
        ibkr_fhsa_account="U-FHSA",
        _env_file=None,
    )

    assert settings.ibkr_execution_account(logical_account) == "DU1234567"


def test_paper_execution_refuses_a_funded_account_id():
    settings = Settings(environment="paper", ibkr_paper_account="U1234567", _env_file=None)

    with pytest.raises(RuntimeError, match="starting with DU"):
        settings.ibkr_execution_account("tfsa")


def test_paper_execution_requires_an_account_id():
    settings = Settings(environment="paper", _env_file=None)

    with pytest.raises(RuntimeError, match="IBKR_PAPER_ACCOUNT is not configured"):
        settings.ibkr_execution_account("tfsa")


def test_legacy_singular_paper_account_is_supported_only_when_unambiguous():
    settings = Settings(environment="paper", ibkr_account="DU7654321", _env_file=None)
    assert settings.ibkr_execution_account("tfsa") == "DU7654321"

    conflicting = Settings(
        environment="paper",
        ibkr_paper_account="DU1234567",
        ibkr_account="DU7654321",
        _env_file=None,
    )
    with pytest.raises(RuntimeError, match="disagree"):
        conflicting.ibkr_execution_account("tfsa")


def test_execution_account_refuses_live_routing_even_when_old_ack_gate_is_true():
    settings = Settings(
        environment="live",
        live_trading_acknowledged=True,
        ibkr_paper_account="DU1234567",
        ibkr_tfsa_account="U-TFSA",
        _env_file=None,
    )

    with pytest.raises(RuntimeError, match="live-account routing is disabled"):
        settings.ibkr_execution_account("tfsa")


def test_paper_trading_settings_are_part_of_settings_and_read_from_the_environment(monkeypatch):
    from ibkr_trader.config import PaperTradingSettings, Settings

    monkeypatch.setenv("PAPER_CAPITAL_CAD", "25000")
    monkeypatch.setenv("TRADING_HALTED", "true")
    settings = Settings(_env_file=None)

    assert isinstance(settings, PaperTradingSettings)
    assert settings.paper_capital_cad == 25_000.0
    assert settings.trading_halted is True
    assert settings.paper_trading_enabled is False  # off unless switched on
    assert settings.paper_strategy == "momentum_lt"
    assert settings.environment == "paper"


def test_archive_settings_are_part_of_settings_and_read_from_the_environment(monkeypatch):
    from ibkr_trader.config import ArchiveSettings

    assert Settings(_env_file=None).archive_backend == "none"  # an install opts in
    monkeypatch.setenv("ARCHIVE_BACKEND", "local")
    monkeypatch.setenv("ARCHIVE_BARS_OLDER_THAN_DAYS", "30")
    settings = Settings(_env_file=None)

    assert isinstance(settings, ArchiveSettings)
    assert settings.archive_backend == "local"
    assert settings.archive_bars_older_than_days == 30


def test_settings_declares_each_field_once():
    """Two branches adding the same field merge cleanly when they add it in different places,
    and Python keeps the last one silently -- comment, default and all."""
    import ast
    import inspect
    from collections import Counter

    from ibkr_trader import config

    tree = ast.parse(inspect.getsource(config))
    # Settings and its bases: a field re-declared in the subclass would shadow the base's.
    own = {cls.__name__ for cls in Settings.__mro__ if cls.__module__ == config.__name__}
    assert own == {"Settings", "PaperTradingSettings", "ArchiveSettings"}
    body = [
        node
        for cls in tree.body
        if isinstance(cls, ast.ClassDef) and cls.name in own
        for node in cls.body
    ]
    names = Counter(
        n.target.id for n in body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
    )

    assert [name for name, count in names.items() if count > 1] == []

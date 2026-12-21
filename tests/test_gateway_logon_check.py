"""The acceptance check's reading of the IB Gateway log (`checks/gateway_logon.py`)."""

import datetime as dt
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "checks" / "gateway_logon.py"
spec = importlib.util.spec_from_file_location("gateway_logon_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NOW = dt.datetime(2026, 12, 29, 12, 0)


def line(utc: str, text: str) -> str:
    return f"{utc}.123456789Z 2026-12-27 00:00:00:000 IBC: {text}\n"


def values(*lines: str, connected: bool = True) -> dict[str, int]:
    rows = check.report(lines, NOW, connected)
    return {name: int(value) for name, value in (r.split(" = ") for r in rows)}


def test_a_sunday_login_after_the_token_void_counts_once_per_sunday() -> None:
    found = values(
        # Sunday 2026-12-27 07:05 ET = 12:05 UTC, twice that morning.
        line("2026-12-27T12:05:20", "Login has completed"),
        line("2026-12-27T12:30:00", "Login has completed"),
    )
    assert found["sunday_fresh_logins"] == 1


def test_a_login_before_the_token_void_is_not_fresh() -> None:
    # Sunday 00:08 ET = 05:08 UTC: the restart that still had a valid token.
    found = values(line("2026-12-27T05:08:00", "Login has completed"))
    assert found["sunday_fresh_logins"] == 0


def test_a_weekday_login_is_not_a_sunday_logon() -> None:
    # Monday 2026-12-21 11:43 ET.
    found = values(line("2026-12-21T16:43:19", "Login has completed"))
    assert found["sunday_fresh_logins"] == 0


def test_eastern_time_follows_daylight_saving() -> None:
    assert check.to_eastern(dt.datetime(2027, 7, 4, 12, 0)).hour == 8
    assert check.to_eastern(dt.datetime(2027, 1, 4, 12, 0)).hour == 7


def test_a_logged_out_dialog_with_no_attempt_is_stuck() -> None:
    # The 2026-12-21 symptom: Monday 00:05 ET restart, dialog LOGGED_OUT, nothing after.
    found = values(
        line("2026-12-28T05:05:00", "Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT")
    )
    assert found["stuck_logged_out"] == 1


def test_a_logged_out_dialog_followed_by_a_login_is_not_stuck() -> None:
    found = values(
        line("2026-12-28T05:05:00", "Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT"),
        line("2026-12-28T05:05:01", "Login attempt: 1"),
    )
    assert found["stuck_logged_out"] == 0


def test_a_dialog_opened_moments_ago_is_not_judged_yet() -> None:
    recent = (NOW - dt.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")
    found = values(line(recent, "Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT"))
    assert found["stuck_logged_out"] == 0


def test_untimestamped_lines_are_ignored_and_the_probe_is_reported() -> None:
    found = values("autorestart file not found\n", connected=False)
    assert found == {"sunday_fresh_logins": 0, "stuck_logged_out": 0, "api_connected": 0}

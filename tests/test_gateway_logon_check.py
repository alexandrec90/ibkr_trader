"""The acceptance check's reading of the IB Gateway log (`checks/gateway_logon.py`)."""

import datetime as dt
import importlib.util
import tomllib
from pathlib import Path

import pytest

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
    assert found == {
        "mondays_up_after_a_cold_sunday": 0,
        "sunday_fresh_logins": 0,
        "stuck_logged_out": 0,
        "api_connected": 0,
    }


def test_a_cold_restart_closing_the_session_is_not_a_login() -> None:
    # IBC's own line at 02:04:59 ET on Sunday 2026-12-27, as the cold restart began.
    found = values(
        line("2026-12-27T07:04:59", "Login has completed: exiting via [File, Close] menu")
    )
    assert found["sunday_fresh_logins"] == 0


# One good week, as the gateway logged its parts on 2026-12-26 and 27, all in UTC.
SUNDAY_LOGIN = line("2026-12-27T07:05:43", "Login has completed")
NIGHT_RESTART = line("2026-12-28T04:59:00", "detected dialog entitled: Restart in progress")
NIGHT_LOGIN = line("2026-12-28T04:59:51", "Login has completed")
MONDAY_CLIENT = "2026-12-28T14:31:00.1Z remove Client 1\n"
GOOD_WEEK = (SUNDAY_LOGIN, NIGHT_RESTART, NIGHT_LOGIN, MONDAY_CLIENT)


def test_a_cold_sunday_then_a_restart_that_logs_in_is_a_monday_up() -> None:
    assert values(*GOOD_WEEK)["mondays_up_after_a_cold_sunday"] == 1


@pytest.mark.parametrize("missing", GOOD_WEEK)
def test_every_part_of_the_week_is_needed(missing: str) -> None:
    """The Sunday login alone closed the check before the restart it is about had run."""
    found = values(*(part for part in GOOD_WEEK if part != missing))
    assert found["mondays_up_after_a_cold_sunday"] == 0


def test_a_night_restart_that_logs_in_past_midnight_counts() -> None:
    # Saturday's took from 23:59 to 00:47 on 2026-12-27.
    late = line("2026-12-28T05:47:26", "Login has completed")
    found = values(SUNDAY_LOGIN, NIGHT_RESTART, late, MONDAY_CLIENT)
    assert found["mondays_up_after_a_cold_sunday"] == 1


def test_a_login_after_the_us_open_is_the_symptom_not_a_monday_up() -> None:
    # Monday 2026-12-21: down from the open until someone logged it in at 11:43 ET.
    late = line("2026-12-28T16:43:19", "Login has completed")
    client = "2026-12-28T17:00:00.1Z remove Client 1\n"
    found = values(SUNDAY_LOGIN, NIGHT_RESTART, late, client)
    assert found["mondays_up_after_a_cold_sunday"] == 0


def test_a_client_served_on_another_day_says_nothing_of_monday() -> None:
    tuesday = "2026-12-29T14:31:00.1Z remove Client 1\n"
    found = values(SUNDAY_LOGIN, NIGHT_RESTART, NIGHT_LOGIN, tuesday)
    assert found["mondays_up_after_a_cold_sunday"] == 0


def test_the_check_waits_for_the_whole_week_and_bounds_what_the_script_prints() -> None:
    toml = tomllib.loads(SCRIPT.with_name("gateway-sunday-logon.toml").read_text("utf-8"))
    assert toml["case"] == "mondays_up_after_a_cold_sunday"
    assert toml["measure"] == {
        "mondays_up_after_a_cold_sunday": {"min": 1},
        "stuck_logged_out": {"max": 0},
        "api_connected": {"min": 1},
    }
    assert set(toml["measure"]) <= set(values())

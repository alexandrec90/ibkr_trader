"""Starting `app` starts the gateway: the project's own commands, and `checks/app_start.py`."""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "app_start.py"
spec = importlib.util.spec_from_file_location("app_start_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

BARE = ("docker", "compose", "up", "-d", "--build", "app")
PROFILED = ("docker", "compose", "--profile", "app", "up", "-d", "--build", "app")


def test_no_command_that_starts_app_names_a_profile():
    """Compose activates a named service's own profiles only when none of them is active
    already. `--profile app` therefore leaves `paper-true` off and ib-gateway stopped, which
    is what the Tasks page's command did on 2026-12-24."""
    commands = check.start_commands(REPO_ROOT)
    assert BARE in commands  # the Tasks page's, so the scan is reading the catalog
    assert [c for c in commands if "--profile" in c] == []


def test_the_catalog_scan_finds_only_commands_that_start_app():
    source = f"A = ({PROFILED!r}, {BARE!r}, ('docker', 'compose', 'stop', 'app'), (1, 'app'))"
    assert check.catalog_commands(source) == {PROFILED, BARE}


def test_the_runbook_scan_reads_inline_and_fenced_commands():
    text = (
        "Run `docker compose up -d db app`, not `docker compose up -d db`.\n"
        "```bash\ndocker compose --profile app up -d --build app     # on PC-B\n"
        "docker compose stop app\n```\n"
    )
    assert check.documented_commands(text) == {
        ("docker", "compose", "up", "-d", "db", "app"),
        PROFILED,
    }


def test_a_start_is_only_ever_dry_run():
    assert check.dry_run(BARE) == ("docker", "compose", "up", "--dry-run", "-d", "--build", "app")


def test_left_behind_is_an_app_started_after_the_gateway_stopped():
    down = {"Running": False, "StartedAt": "", "FinishedAt": "2026-12-24T18:16:49.1Z"}
    up = {"Running": True, "StartedAt": "2026-12-24T18:17:23.9Z", "FinishedAt": ""}
    assert check.left_behind(up, down)
    assert not check.left_behind(up, {**down, "Running": True})
    assert not check.left_behind({**up, "Running": False}, down)
    # Stopped while app ran: the collectors job's to bring back, not a start that skipped it.
    assert not check.left_behind({**up, "StartedAt": "2026-12-24T06:19:47Z"}, down)

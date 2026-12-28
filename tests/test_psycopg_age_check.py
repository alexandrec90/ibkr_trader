"""`checks/psycopg_age.py`, the measure behind `checks/psycopg-gets-updates.toml`."""

import importlib.util
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "psycopg_age.py"
spec = importlib.util.spec_from_file_location("psycopg_age_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)


def out(days_ago, *, yanked=False, now=NOW):
    uploaded = (now - timedelta(days=days_ago)).isoformat()
    return [{"upload_time_iso_8601": uploaded, "yanked": yanked}]


def test_it_counts_from_the_oldest_release_the_lock_lacks():
    """The newest one would restart the count at every release, and hide a stuck package."""
    releases = {"3.3.4": out(240), "3.3.5": out(119), "3.3.10": out(20), "3.3.11": out(5)}
    assert check.days_behind("3.3.4", releases, NOW) == 119
    assert check.days_behind("3.3.9", releases, NOW) == 20
    assert check.days_behind("3.3.11", releases, NOW) == 0


@pytest.mark.parametrize(
    "newer",
    [{"3.4.0rc1": out(90)}, {"3.3.12": out(90, yanked=True)}, {"3.3.12": []}],
    ids=["prerelease", "yanked", "no files"],
)
def test_a_release_nobody_should_install_is_not_missed(newer):
    assert check.days_behind("3.3.11", {"3.3.11": out(120), **newer}, NOW) == 0


def write_lock(folder, psycopg, binary):
    (folder / "uv.lock").write_text(
        f'[[package]]\nname = "psycopg"\nversion = "{psycopg}"\n'
        f'[[package]]\nname = "psycopg-binary"\nversion = "{binary}"\n',
        encoding="utf-8",
    )


def test_it_prints_the_worse_of_the_two_packages(tmp_path, capsys):
    write_lock(tmp_path, "3.3.11", "3.3.4")
    releases = {"3.3.4": out(240), "3.3.11": out(40, now=datetime.now(UTC))}
    assert check.main([str(tmp_path)], lambda package: releases) == 0
    assert capsys.readouterr().out == "psycopg_days_behind = 40\n"


def test_an_unread_registry_prints_no_number(tmp_path, capsys):
    write_lock(tmp_path, "3.3.11", "3.3.11")

    def down(package):
        raise OSError("no answer")

    with pytest.raises(OSError, match="no answer"):
        check.main([str(tmp_path)], down)
    assert capsys.readouterr().out == ""


def test_the_toml_bounds_the_name_the_script_prints():
    acceptance = tomllib.loads(
        (REPO_ROOT / "checks" / "psycopg-gets-updates.toml").read_text(encoding="utf-8")
    )
    assert acceptance["measure"] == {"psycopg_days_behind": {"max": 28}}
    assert "psycopg_age.py" in acceptance["run"][0]

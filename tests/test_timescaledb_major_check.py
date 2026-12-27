"""`checks/timescaledb_major.py`, the measure behind `checks/timescaledb-major.toml`."""

import datetime as dt
import importlib.util
import json
import tomllib
from pathlib import Path

import ibkr_trader.db.models as models

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "timescaledb_major.py"
spec = importlib.util.spec_from_file_location("timescaledb_major_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NOW = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.UTC)
STARTED = "2026-12-28T02:00:00.123456789Z"


def stand_in(state=f"true {STARTED}", jobs=None, answer="7", migrating=0):
    """A `docker` whose migration containers are gone after `migrating` looks."""
    looks = []

    def run(argv):
        if argv[0] == "ps":
            looks.append(argv)
            return "abc" if len(looks) <= migrating else ""
        if argv[0] == "inspect":
            return state
        if "psql" in " ".join(argv):
            return answer
        return "" if jobs is None else json.dumps({"jobs": jobs})

    run.looks = looks
    return run


def test_the_silence_runs_from_the_newest_write_of_any_job():
    jobs = {
        "social": {"last_wrote": "2026-12-28T10:30:00+00:00"},
        "macro": {"last_wrote": "2026-12-28T04:00:00+00:00"},
        "paper": {"last_wrote": None},
    }
    assert check.app_rows(stand_in(jobs=jobs), NOW) == [
        "app_running = 1",
        "app_silent_hours = 1.5",
    ]


def test_an_app_that_never_wrote_since_it_started_is_silent_since_then():
    jobs = {"social": {"last_wrote": "2026-12-20T10:00:00+00:00"}}
    assert check.app_rows(stand_in(jobs=jobs), NOW)[1] == "app_silent_hours = 10.0"


def test_an_app_that_is_down_or_cannot_say_is_not_running():
    assert check.app_rows(stand_in(state=f"false {STARTED}", jobs={}), NOW) == ["app_running = 0"]
    assert check.app_rows(stand_in(state=""), NOW) == ["app_running = 0"]
    assert check.app_rows(stand_in(jobs=None), NOW) == ["app_running = 0"]


def test_a_database_that_does_not_answer_reads_as_empty():
    assert check.query(stand_in(answer=""), "SELECT 1") == 0
    assert check.query(stand_in(answer="42"), "SELECT 1") == 42


def test_a_migration_in_progress_is_waited_out_and_not_for_ever():
    slept = []
    run = stand_in(migrating=2)
    check.wait_for_migration(run, slept.append)
    assert slept == [check.WAIT_S] * 2
    check.wait_for_migration(stand_in(migrating=10**6), slept.append)
    assert len(slept) == 2 + check.WAIT_TRIES


def test_every_bound_is_measured_and_every_table_exists(capsys):
    """A bound on a name nothing prints is red for good, and so is a renamed table."""
    declared = tomllib.loads((REPO_ROOT / "checks" / "timescaledb-major.toml").read_text("utf-8"))
    jobs = {"social": {"last_wrote": "2026-12-28T10:30:00+00:00"}}
    assert check.main(stand_in(jobs=jobs)) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    assert set(declared["measure"]) == printed
    # Red would be due before the migration has run, were it any other measure.
    assert declared["case"] == "running_major"
    assert declared["measure"]["running_major"] == {"min": 18}
    tables = set(models.Base.metadata.tables)
    assert {sql.split(" FROM ")[1].split()[0] for sql in list(check.QUERIES.values())[1:]} <= tables


def test_the_copy_without_the_app_is_held_to_every_table_and_not_to_the_app(capsys):
    """DESKTOP-ML5F3PJ holds the data and not the collector."""
    path = REPO_ROOT / "checks" / "timescaledb-major-desktop-ml5f3pj.toml"
    declared = tomllib.loads(path.read_text("utf-8"))
    assert check.main(stand_in(state=f"false {STARTED}")) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    assert set(declared["measure"]) == printed - {"app_running"} == set(check.QUERIES)
    assert declared["on"] == "DESKTOP-ML5F3PJ"
    assert declared["measure"]["running_major"] == {"min": 18}


def test_it_names_the_containers_the_migration_works_in():
    source = (REPO_ROOT / "scripts" / "db-major.py").read_text("utf-8")
    old, new = check.MIGRATING
    assert f'SOURCE, TARGET = "{old}", "{new}"' in source

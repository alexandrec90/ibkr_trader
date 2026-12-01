"""`scripts/e2e.py`: the contract devkit's nightly `devkit-local-e2e` job reads.

pytest itself is faked: what is asserted is the exit code and the `FAILED <id>` lines the
fix pass groups by, for each shape of junit report a run can leave -- and, through a real
`--collect-only`, that the default run deselects the tier and the tier's own run selects it.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TIER_TEST = "tests/test_e2e_postgres.py"


def load_script() -> ModuleType:
    path = REPO_ROOT / "scripts" / "e2e.py"
    name = "_test_e2e_script"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


JUNIT_ROW = '<testcase classname="tests.test_x" name="test_{name}">{body}</testcase>'


def junit(*rows: str) -> str:
    return f'<testsuites><testsuite name="pytest">{"".join(rows)}</testsuite></testsuites>'


def passed(name: str = "ok") -> str:
    return JUNIT_ROW.format(name=name, body="")


def ended(tag: str, name: str, message: str) -> str:
    return JUNIT_ROW.format(name=name, body=f'<{tag} message="{message}">detail</{tag}>')


@pytest.fixture
def e2e(monkeypatch, tmp_path) -> ModuleType:
    """The script, reporting into a temp tree rather than this checkout's `logs/`."""
    script = load_script()
    monkeypatch.setattr(script, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(script, "REPORT", tmp_path / "logs" / "e2e-junit.xml")
    return script


def run_e2e(
    script, report: str | None, code: int = 0, env=None, argv=(), docker: str = ""
) -> tuple[int, list]:
    """`main` over a fake pytest that writes `report`; `(exit code, argvs it was given)`.

    `docker=""` is "not on PATH", so only pytest is run unless a test names a docker.
    """
    seen = []

    def runner(cmd, **kwargs):
        seen.append(cmd)
        if cmd[0] == docker:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if report is not None:
            script.REPORT.write_text(report, encoding="utf-8")
        return SimpleNamespace(returncode=code, stdout="pytest said\n", stderr="")

    return script.main(list(argv), runner=runner, env=env or {}, docker=docker), seen


def _collect(*extra: str) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-m", "pytest", TIER_TEST, "--collect-only", "-q"]
    argv += ["-p", "no:cacheprovider", *extra]
    return subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, text=True, check=False)


def test_the_tier_is_deselected_by_default_and_selected_by_its_own_run():
    """The default run must stay the hermetic suite CI runs, and the tier's `-m` must
    really replace the one in `addopts`: pytest is the only witness to both."""
    default = _collect()
    assert default.returncode == 5, default.stdout + default.stderr  # 5: nothing collected
    tier = _collect("-m", "ci_e2e")
    assert tier.returncode == 0, tier.stdout + tier.stderr
    assert "test_the_chain_migrates_an_empty_postgres" in tier.stdout
    # It needs a server, not this PC, so the local tier does not hold it.
    assert _collect("-m", "local").returncode == 5


def test_no_local_test_is_left_so_the_pc_leaves_the_project_to_ci():
    """`[delivery] e2e = "ci"` tells devkit's PC job to skip this project; it must not
    say so while a `local` test still exists, or that test would never run."""
    import tomllib

    config = tomllib.loads((REPO_ROOT / ".devkit.toml").read_text(encoding="utf-8"))
    assert config["delivery"]["e2e"] == "ci"
    mark = "pytest.mark." + "local"  # spelled apart, so this file does not match itself
    marked = [
        path.name
        for path in (REPO_ROOT / "tests").rglob("test_*.py")
        if mark in path.read_text(encoding="utf-8")
    ]
    assert marked == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], ("local", [])),
        (["tests/test_x.py::test_y"], ("local", ["tests/test_x.py::test_y"])),
        (["--ci"], ("ci_e2e", [])),
        (["--ci", "tests/test_x.py::test_y"], ("ci_e2e", ["tests/test_x.py::test_y"])),
        (["tests/test_x.py::test_y", "--ci"], ("ci_e2e", ["tests/test_x.py::test_y"])),
    ],
)
def test_ci_flag_picks_the_tier_and_keeps_the_ids(argv, expected):
    assert load_script().split_args(argv) == expected


def test_main_with_ci_selects_the_ci_tier(e2e, capsys):
    code, seen = run_e2e(e2e, junit(passed(), ended("failure", "bad", "boom")), 1, argv=["--ci"])
    assert code == 1
    assert seen[0][seen[0].index("-m", 9) + 1] == "ci_e2e"
    assert "--ci" not in seen[0]
    assert "FAILED tests/test_x.py::test_bad - boom" in capsys.readouterr().out


def test_main_with_ci_fails_a_skip_under_devkit_e2e(e2e):
    report = junit(passed(), ended("skipped", "away", "no db"))
    assert run_e2e(e2e, report, env={e2e.ENV_FLAG: "1"}, argv=["--ci"])[0] == 1


def test_main_with_ci_is_red_when_nothing_ran(e2e, capsys):
    assert run_e2e(e2e, None, argv=["--ci"])[0] == 1
    assert "no ci_e2e test executed, which is not a pass" in capsys.readouterr().out


def test_the_pr_gate_runs_the_ci_tier_on_the_default_branch_only():
    gate = (REPO_ROOT / ".github" / "workflows" / "pr-gate.yml").read_text(encoding="utf-8")
    job = gate[gate.index("\n  e2e:") :]
    assert "scripts/e2e.py --ci" in job
    assert "github.event_name != 'pull_request'" in job
    assert "needs: devkit" in job
    assert "mirror.gcr.io/timescale/timescaledb" in job


def test_the_e2e_job_syncs_every_extra_the_check_job_does():
    """`--ci` collects all of tests/ when no module marks the tier (and a named id may sit
    in any module), so a module-level importorskip is a collection skip,
    and under DEVKIT_E2E a skip is red. The first E2E job synced only `ui` and went red on
    six modules (duckdb, plotly, alphalens, lightgbm): the two sync lines must match."""
    gate = (REPO_ROOT / ".github" / "workflows" / "pr-gate.yml").read_text(encoding="utf-8")
    syncs = [line.strip() for line in gate.splitlines() if line.strip().startswith("run: uv sync")]
    assert len(syncs) == 2, f"expected the check and E2E sync steps, found {syncs}"
    assert syncs[0] == syncs[1], f"the E2E job syncs {syncs[1]!r}, the check job {syncs[0]!r}"


def test_the_tier_installs_the_ui_extra_and_leaves_the_lock_and_venv_alone():
    """Without `ui` the tier cannot import the app; `--frozen` keeps `uv.lock` untouched,
    which the nightly job requires; `--inexact` keeps the checkout's other extras."""
    argv = load_script().pytest_argv(Path("report.xml"))
    assert argv[:9] == [
        "uv",
        "run",
        "--frozen",
        "--inexact",
        "--extra",
        "ui",
        "python",
        "-m",
        "pytest",
    ]
    assert argv[argv.index("-m", 9) + 1] == "local"
    assert "--junitxml=report.xml" in argv


def test_the_ci_tier_collects_its_own_module_alone():
    argv = load_script().pytest_argv(Path("report.xml"), marker="ci_e2e")
    assert argv[argv.index("-m", 9) + 1] == "ci_e2e"
    assert TIER_TEST in argv and "tests" not in argv


# Spelled apart, so this file is not itself a module that marks a test `local`.
LOCAL_MARK = "pytest.mark." + "local"


def test_the_tier_collects_only_the_modules_that_mark_a_test_of_its_marker(tmp_path):
    """A whole-`tests` run imported every module first, and an `importorskip` of an extra
    the static checkout lacks (lightgbm, plotly) was a collection skip, which failed the
    scheduled run although no test of that module is in the tier."""
    script = load_script()
    tests = tmp_path / "tests"
    (tests / "sub").mkdir(parents=True)
    (tests / "test_db.py").write_text(f"pytestmark = {LOCAL_MARK}\n", encoding="utf-8")
    (tests / "sub" / "test_one.py").write_text(f"@{LOCAL_MARK}\ndef test_x(): ...\n")
    (tests / "test_pg.py").write_text("pytestmark = pytest.mark.ci_e2e\n", encoding="utf-8")
    (tests / "test_ml.py").write_text('pytest.importorskip("lightgbm")\n', encoding="utf-8")
    (tests / "helper.py").write_text(f"{LOCAL_MARK}\n", encoding="utf-8")
    assert script.tier_modules(tmp_path) == ["tests/sub/test_one.py", "tests/test_db.py"]
    assert script.tier_modules(tmp_path, "ci_e2e") == ["tests/test_pg.py"]


def test_a_tree_that_marks_nothing_still_runs_tests_and_reports_nothing_ran(tmp_path):
    (tmp_path / "tests").mkdir()
    assert load_script().tier_modules(tmp_path) == ["tests"]
    assert load_script().tier_modules(tmp_path, "ci_e2e") == ["tests"]


def test_the_db_container_is_started_before_pytest(e2e, capsys):
    """A Docker reset left no `db` container, and the nightly run on an idle PC had nobody
    to start one: every tier test failed on `nothing accepts connections on 5433`."""
    code, seen = run_e2e(e2e, junit(passed()), docker="docker")
    assert code == 0
    assert seen[0] == ["docker", "compose", "up", "-d", "--wait", "db"]
    assert seen[1][:2] == ["uv", "run"]
    assert "docker" not in capsys.readouterr().out.split("report in")[0]


def test_a_caller_that_provides_the_database_gets_no_compose_db(e2e, capsys):
    """CI's `E2E` job sets `DATABASE_URL` at its service container: a compose `db` there
    would be a second server nobody reads, on a runner with no `.env`."""
    env = {e2e.DB_URL_VAR: "postgresql+psycopg://u@127.0.0.1:5432/x"}
    code, seen = run_e2e(e2e, junit(passed()), env=env, argv=["--ci"], docker="docker")
    assert code == 0
    assert [cmd[0] for cmd in seen] == ["uv"]
    assert "docker" not in capsys.readouterr().out.split("report in")[0]


def test_a_db_that_would_not_start_is_named_and_the_tests_still_run(e2e, capsys):
    def runner(cmd, **kwargs):
        if cmd[0] == "docker":
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon is not running\n")
        e2e.REPORT.write_text(junit(passed()), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    assert e2e.main([], runner=runner, env={}, docker="docker") == 0
    out = capsys.readouterr().out
    assert "docker compose exited 1 starting db: daemon is not running" in out


def test_db_argv_waits_for_the_compose_db_to_be_healthy():
    assert load_script().db_argv("d.exe") == ["d.exe", "compose", "up", "-d", "--wait", "db"]


def test_start_db_runs_compose_from_the_root_and_reports_only_a_failure(tmp_path):
    script = load_script()
    calls = []

    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs["cwd"]))
        return SimpleNamespace(returncode=int(cmd[0] == "bad"), stdout="out\n", stderr="")

    assert script.start_db(runner, "docker", tmp_path) == []
    assert calls == [(script.db_argv("docker"), tmp_path)]
    assert script.start_db(runner, "bad", tmp_path) == [
        "e2e: docker compose exited 1 starting db: out"
    ]
    assert script.start_db(runner, None, tmp_path)[0].startswith("e2e: docker is not on PATH")
    assert len(calls) == 2


def test_no_docker_on_path_is_said_and_starts_nothing(e2e, capsys):
    _, seen = run_e2e(e2e, junit(passed()))
    assert len(seen) == 1
    assert "docker is not on PATH" in capsys.readouterr().out


def test_a_tree_with_no_venv_runs_without_the_sessions_no_sync(tmp_path):
    """A devkit session's `UV_NO_SYNC` reached a run in a tree with no `.venv`: `uv run`
    made an empty one, installed nothing, and the run ended `No module named pytest`."""
    script = load_script()
    session = {script.NO_SYNC: "1", "KEPT": "x"}
    assert script.run_env(session, tmp_path) == {"KEPT": "x", "PYTHONUTF8": "1"}
    (tmp_path / ".venv").mkdir()
    assert script.run_env(session, tmp_path)[script.NO_SYNC] == "1", "a borrowed .venv stays"


def test_named_tests_replace_the_tree_but_stay_in_the_tier():
    argv = load_script().pytest_argv(Path("r.xml"), ["tests/test_x.py::test_y"])
    assert "tests/test_x.py::test_y" in argv and "tests" not in argv
    assert argv[argv.index("-m", 9) + 1] == "local"


@pytest.mark.parametrize(
    ("classname", "name", "ident"),
    [
        ("tests.test_x", "test_y", "tests/test_x.py::test_y"),
        ("tests.test_x.TestZ", "test_y", "tests/test_x.py::TestZ::test_y"),
        ("", "tests.test_x", "tests.test_x"),
    ],
)
def test_ids_read_as_pytests_summary_reads_them(classname, name, ident):
    assert load_script().pytest_id(classname, name) == ident


def test_an_unreadable_report_is_no_cases(e2e, tmp_path):
    assert e2e.cases(tmp_path / "absent.xml") == []
    broken = tmp_path / "broken.xml"
    broken.write_text("<testsuites><oops", encoding="utf-8")
    assert e2e.cases(broken) == []


def test_cases_reads_each_outcome(e2e, tmp_path):
    report = tmp_path / "r.xml"
    rows = (passed(), ended("failure", "bad", "boom"), ended("skipped", "away", "why"))
    report.write_text(junit(*rows), encoding="utf-8")
    assert [(c.ident, c.outcome) for c in e2e.cases(report)] == [
        ("tests/test_x.py::test_ok", e2e.PASSED),
        ("tests/test_x.py::test_bad", e2e.FAILED),
        ("tests/test_x.py::test_away", e2e.SKIPPED),
    ]


def test_a_green_run_exits_zero_and_prints_no_failure(e2e, capsys):
    code, seen = run_e2e(e2e, junit(passed()))
    assert code == 0
    assert len(seen) == 1
    out = capsys.readouterr().out
    assert "FAILED" not in out
    assert "e2e: report in logs/e2e-junit.xml" in out


def test_a_failure_exits_with_pytests_code_and_names_the_test(e2e, capsys):
    code, _ = run_e2e(e2e, junit(passed(), ended("failure", "bad", "boom")), code=1)
    assert code == 1
    assert "FAILED tests/test_x.py::test_bad - boom" in capsys.readouterr().out


def test_a_fixture_error_is_printed_as_failed(e2e, capsys):
    """pytest's own line says `ERROR`, and the signature is read from `FAILED` lines, so
    a database that stopped answering would be signed by an exit code alone."""
    run_e2e(e2e, junit(ended("error", "down", "connection refused")), code=1)
    assert "FAILED tests/test_x.py::test_down - connection refused" in capsys.readouterr().out


def test_a_skip_is_listed_by_hand_and_fails_under_the_scheduler(e2e, capsys):
    report = junit(passed(), ended("skipped", "away", "no db"))
    assert run_e2e(e2e, report)[0] == 0
    assert "SKIPPED tests/test_x.py::test_away - skipped: no db" in capsys.readouterr().out

    assert run_e2e(e2e, report, env={e2e.ENV_FLAG: "1"})[0] == 1
    assert "FAILED tests/test_x.py::test_away - skipped: no db" in capsys.readouterr().out


@pytest.mark.parametrize("report", [None, junit(), junit(ended("skipped", "s", "why"))])
def test_a_run_that_executed_nothing_is_red_even_by_hand(e2e, capsys, report):
    """A green from zero tests is a skip reported as a pass."""
    assert run_e2e(e2e, report, code=0)[0] == 1
    assert "not a pass" in capsys.readouterr().out


def test_pytests_own_failure_code_survives_a_run_that_executed_nothing(e2e):
    """A usage error or an interrupted run exits 2 or 4, which says more than a bare 1."""
    assert e2e.verdict(4, [], strict=False)[0] == 4
    skipped = e2e.Case("tests/test_x.py::test_y", e2e.SKIPPED, "no db")
    assert e2e.verdict(2, [skipped], strict=True)[0] == 2


def test_a_stale_report_cannot_answer_for_this_run(e2e):
    """Left in place, last night's green would read as tonight's for a pytest that died
    before it wrote one."""
    e2e.REPORT.parent.mkdir(parents=True)
    e2e.REPORT.write_text(junit(passed()), encoding="utf-8")
    assert run_e2e(e2e, None, code=2)[0] == 2


def test_output_that_a_legacy_console_cannot_encode_still_prints(e2e, capsys):
    """A by-hand run on cp1252 must not die printing the traceback it exists to show."""
    assert e2e._printable("caf\N{LATIN SMALL LETTER E WITH ACUTE}") == "caf\\xe9"
    assert run_e2e(e2e, junit(ended("failure", "bad", "\N{RIGHTWARDS ARROW}")), code=1)[0] == 1
    assert "FAILED tests/test_x.py::test_bad - \\u2192" in capsys.readouterr().out

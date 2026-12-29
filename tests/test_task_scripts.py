"""Tests for the non-trivial helper scripts behind the VS Code tasks.

These scripts used to live in `.vscode/`, which is editor configuration and not a
script home. Eight Python files were in there, and `task_artifact_runner.py` was
load-bearing far outside the editor: `scripts/lint-all.py` and `scripts/run-tests.py`
both wrap every invocation in it.

They are in `scripts/` now, with the naming split devkit uses: kebab-case for
entrypoints, snake_case for anything imported as a module (`ingest_fmp_tickers`, which
`aggregate-tickers.py` imports as a sibling).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT / "scripts"


def load_script(name: str) -> ModuleType:
    path = SCRIPT_DIR / name
    module_name = f"_test_vscode_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# Every path the SHARED workspace tasks dispatch to, via devkit's `devkit_project.py`.
# This list replaces a check that parsed `.vscode/tasks.json` and asserted each
# `${workspaceFolder}\scripts\…` reference resolved. That file is gone: all five IBKR
# tasks were hoisted to `alex-projects.code-workspace`, because a task defined in this
# repo is rendered once per WORKTREE — `ibkr_trader` and `ibkr_trader-b` are two folders
# in one multi-root workspace, so each of them appeared twice in the quick-pick.
#
# The reference list is written out rather than parsed because the workspace file lives
# ABOVE this repo and is not in it: a test that read it would pass locally and skip (or
# fail) in CI, where there is no workspace. So the invariant is stated from this side —
# these are the paths this repo promises to keep, and devkit's `--check` reports the
# other direction. A rename that misses one turns a one-click action into a
# missing-script error, which is exactly what the old check existed to prevent.
CONTRACT_ENTRYPOINTS = (
    "run-tests.py",  # Test: Run Suite
    "lint-all.py",  # Lint: Everything / Lint: Changed Files
    "vnc-viewer.py",  # IBKR: Open Gateway VNC Viewer
    "ingest-task.py",  # Ingest: Run Source
    "snapshot-monthly.py",  # Snapshot: Run Monthly
    "backtest-task.py",  # Backtest: Run / Backtest: OOS
    "report-task.py",  # Report: Open Model & Strategy Views / Report: Run Strategy Lab
    "questrade-task.py",  # Questrade: Recommend Orders
    "ui-task.py",  # IBKR: Open Trader UI (devkit's `trader-ui` action)
    "db-revision.py",  # DB: New Migration (Autogenerate)
    # Not a task: devkit's fix pass runs it every half hour (`fix_migrate.py` there).
    "db-upgrade.py",
    # Not dispatched directly, but every one of the above wraps it, so a rename here
    # breaks all of them at once and none of them at import time.
    "task-artifact-runner.py",
)


@pytest.mark.parametrize("name", CONTRACT_ENTRYPOINTS)
def test_every_dispatched_entrypoint_exists(name):
    """A workspace task pointing at a moved script fails only when someone clicks it."""
    assert (SCRIPT_DIR / name).is_file(), f"scripts/{name} is dispatched by a workspace task"


def test_this_repo_ships_no_project_level_tasks():
    """The five IBKR tasks live in the workspace block now, taking the checkout as a
    picker. A `.vscode/tasks.json` here would reintroduce the per-worktree duplicate."""
    assert not (REPO_ROOT / ".vscode" / "tasks.json").exists(), (
        "tasks belong in alex-projects.code-workspace, scoped with devkit_project.py's "
        "`projects=` field, not in a per-worktree file"
    )


def test_no_python_lives_under_dot_vscode():
    """`.vscode/` is editor configuration, not a script home.

    Eight scripts were in there, and the one that mattered most was invisible from the
    outside: `scripts/lint-all.py` and `scripts/run-tests.py` — the paths the SHARED
    workspace tasks call — both wrapped every invocation in `.vscode/
    task_artifact_runner.py`.
    """
    stray = sorted(p.name for p in (REPO_ROOT / ".vscode").glob("*.py"))
    assert stray == [], f"scripts belong in scripts/, not .vscode/: {stray}"


def test_ingest_task_resolves_defaults_and_runs_the_artifact_wrapper(monkeypatch):
    script = load_script("ingest-task.py")
    completed = SimpleNamespace(returncode=7)
    calls = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)) or completed,
    )

    mode, arg = script.parse_args(["fmp-price-one", "--arg", "  "])
    assert mode == "fmp-price-one"
    assert script.build_argv(mode, arg)[-5:] == [
        "ingest",
        "prices",
        "NVDA",
        "--source",
        "fmp",
    ]
    assert script.main(["fmp-price-one"]) == 7
    assert calls == [(script.build_argv("fmp-price-one", ""), {"cwd": script.REPO_ROOT})]


def _cli_modes() -> list[str]:
    script = load_script("ingest-task.py")
    return sorted(mode for mode, (_, argv, _) in script.MODES.items() if argv[:2] == script.CLI)


@pytest.mark.parametrize("mode", _cli_modes())
def test_every_cli_ingest_mode_parses_against_the_real_cli(mode):
    """The `reddit` mode ran `ingest reddit --limit` after data-lake retired that connector:
    a mode table nothing checks fails only when someone picks it. Parse each mode's argv
    with the real Typer app so a removed command or option fails here. The trailing
    `--help` is eager, so nothing runs, but click still rejects an unknown command or
    option while parsing, before it gets there."""
    from typer.testing import CliRunner

    from ibkr_trader import cli

    script = load_script("ingest-task.py")
    argv = script.build_argv(mode, "")
    # Everything after the runner's `--` and the `-m ibkr_trader.cli` it hands python.
    args = argv[argv.index("--") + 1 + len(script.CLI) :]
    result = CliRunner().invoke(cli.app, [*args, "--help"])
    assert result.exit_code == 0, f"mode {mode!r} ({' '.join(args)}): {result.output}"


def test_lint_all_main_runs_each_gate_for_changed_python(monkeypatch):
    script = load_script("lint-all.py")
    calls = []
    monkeypatch.setattr(script, "changed_paths", lambda: ["CLAUDE.md", "scripts/example.py"])
    monkeypatch.setattr(script, "align_shared_sibling", lambda: calls.append(("align", [])))
    monkeypatch.setattr(
        script,
        "run_artifact",
        lambda name, args: calls.append((name, args)) or 0,
    )

    assert script.main(["--changed"]) == 0
    assert calls == [
        ("align", []),  # before `uv run` syncs against the shared ../data-lake
        ("lint", ["-m", "ruff", "check", "scripts/example.py"]),
        ("format-check", ["-m", "ruff", "format", "--check", "scripts/example.py"]),
        ("typecheck", ["-m", "mypy", "src"]),
    ]


def test_run_tests_aligns_the_shared_sibling_before_uv_run_syncs(monkeypatch):
    script = load_script("run-tests.py")
    calls = []
    monkeypatch.setattr(script, "align_shared_sibling", lambda: calls.append("align"))
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command[:2]) or SimpleNamespace(returncode=0),
    )
    assert script.main(["-k", "x"]) == 0
    assert calls == ["align", ["uv", "run"]]


@pytest.mark.parametrize("name", ["lint-all.py", "run-tests.py"])
def test_the_runners_hand_this_tree_to_the_vendored_pin_re_check(monkeypatch, name):
    """devkit 0db0d931 / 941b7470: a sibling tree cut off another data-lake pin moved the
    shared `../data-lake`, and `uv run` relocked `uv.lock` against it."""
    script = load_script(name)
    seen = []
    monkeypatch.setitem(sys.modules, "toolchain", SimpleNamespace(align_path_sources=seen.append))
    script.align_shared_sibling()
    assert seen == [script.ROOT]


@pytest.mark.parametrize("name", ["lint-all.py", "run-tests.py"])
def test_a_vendored_toolchain_without_the_re_check_changes_nothing(monkeypatch, name):
    script = load_script(name)
    monkeypatch.setitem(sys.modules, "toolchain", SimpleNamespace())
    script.align_shared_sibling()  # no AttributeError: a pre-pull copy is simply skipped


def test_lint_all_names_the_changed_files_it_has_no_linter_for(monkeypatch, capsys):
    """devkit afd00d21: a diff of CLAUDE.md and two workflows printed "no changed Python
    files; nothing to do", which a fixer read as those files having been checked."""
    script = load_script("lint-all.py")
    changed = ["CLAUDE.md", ".github/workflows/pr-gate.yml", ".github/workflows/nightly.yml"]
    monkeypatch.setattr(script, "changed_paths", lambda: changed)
    monkeypatch.setattr(script, "run_artifact", lambda name, args: pytest.fail("ran a linter"))

    assert script.main(["--changed"]) == 0
    out = capsys.readouterr().out
    assert "3 changed file(s)" in out and ".github/workflows/pr-gate.yml" in out
    assert "only Python is linted here" in out


def test_lint_all_nothing_to_do_shows_five_names_and_says_a_clean_tree_is_clean(capsys):
    script = load_script("lint-all.py")
    assert script.nothing_to_do([f"docs/{n}.md" for n in range(7)]) == 0
    out = capsys.readouterr().out
    assert "7 changed file(s)" in out and "docs/4.md, ..." in out and "docs/5.md" not in out
    assert script.nothing_to_do([]) == 0
    assert "no changed files; nothing to do" in capsys.readouterr().out


def test_changed_paths_takes_every_file_type_in_the_diff(tmp_path, monkeypatch):
    script = load_script("lint-all.py")
    for name in ("a.py", "CLAUDE.md"):
        (tmp_path / name).write_text("x\n", encoding="utf-8")
    answers = {"diff": "a.py\ngone.py\n", "ls-files": "CLAUDE.md\n"}

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, answers[command[1]], "")

    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script.subprocess, "run", fake_run)
    assert script.changed_paths() == ["CLAUDE.md", "a.py"], "a deleted path is dropped"


def test_docker_prune_never_requests_volume_deletion(monkeypatch):
    script = load_script("docker-prune.py")
    commands = []

    def fake_step(_label, command):
        commands.append(command)
        return 0

    monkeypatch.setattr(script, "step", fake_step)
    monkeypatch.setattr(script, "run", lambda _command: (0, "ibkr_trader_pgdata18"))

    script.prune()

    assert commands == [
        ["docker", "compose", "down"],
        ["docker", "system", "prune", "-af"],
        ["docker", "builder", "prune", "-af"],
    ]
    assert all("--volumes" not in command for command in commands)
    assert all(command[:3] != ["docker", "volume", "prune"] for command in commands)


def test_docker_prune_stops_if_protected_volume_is_missing(monkeypatch, capsys):
    script = load_script("docker-prune.py")
    monkeypatch.setattr(script, "run", lambda _command: (0, "ibkr_trader_pgdata\nother"))
    # A PC still on, or never on, PostgreSQL 16 has one of the two, and that one is watched.
    assert script.protected_volumes() == ["ibkr_trader_pgdata"]

    monkeypatch.setattr(script, "run", lambda _command: (0, "some_other_volume"))
    with pytest.raises(SystemExit, match="2"):
        script.assert_volumes_survived(["ibkr_trader_pgdata"])
    assert "protected volume(s) missing" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="2"):
        script.protected_volumes()
    assert "no database volume found" in capsys.readouterr().out


def test_reorder_todo_moves_complete_items_and_is_idempotent():
    script = load_script("reorder-todo.py")
    source = (
        "# Work\n\n"
        "- [x] completed first\n"
        "  continuation stays attached\n"
        "- [ ] active item\n\n"
        "## ✅ Done\n\n"
        "- [X] completed second\n"
    )

    result = script.reorder(source)

    assert result == (
        "# Work\n\n"
        "- [ ] active item\n\n"
        "## ✅ Done\n\n"
        "- [x] completed first\n"
        "  continuation stays attached\n"
        "- [X] completed second\n"
    )
    assert script.reorder(result) == result


def test_ingest_ticker_helper_continues_after_a_symbol_failure(monkeypatch, tmp_path, capsys):
    script = load_script("ingest_fmp_tickers.py")
    ticker_file = tmp_path / "tickers.txt"
    ticker_file.write_text("# comment\nAAPL\n\nMSFT\n", encoding="utf-8")
    connector = SimpleNamespace()

    def fetch(*, symbol):
        if symbol == "AAPL":
            raise RuntimeError("provider unavailable")
        return 12

    connector.fetch = fetch
    monkeypatch.setattr(
        script,
        "parse_args",
        lambda: argparse.Namespace(tickers="tickers.txt", source="fmp"),
    )
    monkeypatch.setattr(script, "make_connector", lambda _source: connector)
    monkeypatch.setattr(script.pathlib.Path, "resolve", lambda _self: tmp_path / "scripts" / "x")

    assert script.main() == 1
    output = capsys.readouterr().out
    assert "AAPL: failed: RuntimeError: provider unavailable" in output
    assert "MSFT: upserted 12 bars" in output
    assert "failed_tickers: AAPL" in output


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("fmp", "data_lake.ingestion.market.fmp.FmpConnector"),
        ("yahoo", "data_lake.ingestion.market.yahoo.YahooConnector"),
        (
            "yahoo-fundamentals",
            "data_lake.ingestion.market.yahoo_fundamentals.YahooFundamentalsConnector",
        ),
    ],
)
def test_ingest_ticker_helper_builds_the_data_lake_connector(source, expected):
    # Unstubbed on purpose: the test above replaces make_connector, which is how this script
    # kept importing `ibkr_trader.ingestion` for months after ingestion moved to data-lake.
    script = load_script("ingest_fmp_tickers.py")

    connector = script.make_connector(source)

    cls = type(connector)
    assert f"{cls.__module__}.{cls.__qualname__}" == expected


def test_ingest_ticker_helper_wires_the_lake_before_fetching(monkeypatch, tmp_path):
    # The connectors read settings and sessions off data_lake.configure(); the CLI callback
    # does that for every subcommand, but this script calls the connectors directly.
    script = load_script("ingest_fmp_tickers.py")
    (tmp_path / "tickers.txt").write_text("AAPL\n", encoding="utf-8")
    events: list[str] = []
    connector = SimpleNamespace(fetch=lambda *, symbol: events.append(f"fetch {symbol}") or 1)
    monkeypatch.setattr(
        script, "parse_args", lambda: argparse.Namespace(tickers="tickers.txt", source="fmp")
    )
    monkeypatch.setattr(script, "configure_lake", lambda: events.append("configure"))
    monkeypatch.setattr(script, "make_connector", lambda _source: connector)
    monkeypatch.setattr(script.pathlib.Path, "resolve", lambda _self: tmp_path / "scripts" / "x")

    assert script.main() == 0
    assert events == ["configure", "fetch AAPL"]


def test_vnc_viewer_removes_auth_file_after_viewer_exits(monkeypatch, tmp_path):
    script = load_script("vnc-viewer.py")
    auth_file = tmp_path / "auth"
    auth_file.write_bytes(b"secret")
    commands = []
    monkeypatch.setattr(script, "fetch_auth_file", lambda: auth_file)
    monkeypatch.setattr(script.sys, "argv", ["vnc-viewer.py", "viewer.exe"])

    def fake_run(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(script.subprocess, "run", fake_run)

    assert script.main() == 7
    assert commands == [
        [
            "viewer.exe",
            "-SecurityTypes",
            "VncAuth",
            "-PasswordFile",
            str(auth_file),
            script.VNC_HOST,
        ]
    ]
    assert not auth_file.exists()


def test_backtest_run_passes_every_selected_window_through():
    script = load_script("backtest-task.py")
    args = script.parse_args(
        [
            "run",
            "--strategy",
            "ml_lt_ridge",
            "--account",
            "tfsa",
            "--universe-file",
            "tickers-etfs.txt",
            "--start",
            "2008-06-02",
            "--eval-start",
            "2010-01-04",
            "--end",
            "2030-01-01",
        ]
    )

    assert script.cli_args(args) == [
        "run",
        "--strategy",
        "ml_lt_ridge",
        "--account",
        "tfsa",
        "--universe-file",
        "tickers-etfs.txt",
        "--start",
        "2008-06-02",
        "--eval-start",
        "2010-01-04",
        "--end",
        "2030-01-01",
    ]


def test_backtest_oos_windows_are_fixed_and_not_selectable():
    """The warm-up and simulation starts are the whole comparability guarantee.

    They were literals in a tasks.json args array; if they ever become options, an OOS
    run stops being comparable to the previously recorded one and nothing says so.
    """
    script = load_script("backtest-task.py")
    args = script.parse_args(["oos", "--account", "rrsp", "--end", "2026-07-01"])
    emitted = script.cli_args(args)

    assert emitted[emitted.index("--start") + 1] == script.OOS_START
    assert emitted[emitted.index("--sim-start") + 1] == script.OOS_SIM_START
    with pytest.raises(SystemExit):
        script.parse_args(
            ["oos", "--account", "rrsp", "--end", "2026-07-01", "--start", "2020-01-01"]
        )


def test_backtest_modes_write_separate_artifacts():
    """A shared artifact would let an OOS run overwrite the evidence from the run that
    prompted it."""
    script = load_script("backtest-task.py")
    run = script.build_argv(script.parse_args(["oos", "--account", "tfsa", "--end", "2026-07-01"]))
    assert run[run.index("--artifact") + 1] == "backtest-oos"
    assert script.ARTIFACTS["run"] != script.ARTIFACTS["oos"]


def test_backtest_reaches_the_cli_as_a_module_not_the_exe_shim():
    """`task-artifact-runner.py` prepends its own `sys.executable`, so the command it
    runs has to be a module command; the old tasks named `.venv\\Scripts\\ibkr-trader.exe`
    directly, which the artifact wrapper cannot invoke."""
    script = load_script("backtest-task.py")
    argv = script.build_argv(script.parse_args(["oos", "--account", "tfsa", "--end", "2026-07-01"]))

    assert argv[1].endswith("task-artifact-runner.py")
    assert argv[argv.index("--") + 1 :][:2] == ["-m", "ibkr_trader.cli"]
    assert not any(part.endswith("ibkr-trader.exe") for part in argv)


def test_backtest_falls_back_to_the_running_interpreter_without_a_venv(tmp_path):
    """VS Code launches tasks with its own PATH, so the venv is looked up explicitly --
    but the script must still run from an activated shell and from CI."""
    script = load_script("backtest-task.py")
    assert script.python_exe(tmp_path) == sys.executable

    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "python.exe").write_text("")
    assert script.python_exe(tmp_path) == str(scripts_dir / "python.exe")


def test_report_views_each_name_the_extra_they_need():
    """A view without its extra dies on an import; one asking for the wrong extra installs
    a dependency nobody needed."""
    script = load_script("report-task.py")
    assert script.EXTRAS == {
        "results": "report",
        "lab": "report",
        "factor": "research",
        "models": "tracking",
        "summary": None,
    }


def test_report_runner_adds_only_the_one_extra_through_uv_run(tmp_path):
    """`uv run --extra` syncs inexactly, so `[ml]` survives adding `[report]`; `uv sync
    --extra report` would have uninstalled it."""
    script = load_script("report-task.py")
    assert script.runner("report", "uv") == ["uv", "run", "--extra", "report", "python"]
    assert script.runner(None, "uv") == ["uv", "run", "python"]
    assert "sync" not in script.runner("report", "uv")


def test_report_runner_falls_back_to_the_venv_without_uv(tmp_path):
    script = load_script("report-task.py")
    assert script.runner("report", None, tmp_path) == [sys.executable]


def test_report_html_views_write_under_reports_not_the_repo_root(tmp_path):
    script = load_script("report-task.py")
    results = script.cli_commands(script.parse_args(["results"]), tmp_path)
    factor = script.cli_commands(script.parse_args(["factor"]), tmp_path)

    assert results == [["report", "--output", str(tmp_path / "backtest-results.html")]]
    assert factor == [["backtest", "factor-report", "--output-dir", str(tmp_path / "factor")]]


def test_report_lab_passes_the_picked_universe_and_account_through(tmp_path):
    script = load_script("report-task.py")
    args = script.parse_args(["lab", "--universe", "sp500", "--account", "tfsa"])

    assert script.cli_commands(args, tmp_path) == [
        [
            "backtest",
            "lab",
            "--universe",
            "sp500",
            "--account",
            "tfsa",
            "--output",
            str(tmp_path / "lab-report.html"),
        ]
    ]


def test_report_lab_requires_both_picks():
    """Defaulted, a task that stopped passing one would simulate a line-up nobody chose."""
    script = load_script("report-task.py")
    with pytest.raises(SystemExit):
        script.parse_args(["lab", "--universe", "sp500"])


def test_report_summary_runs_the_three_terminal_views():
    script = load_script("report-task.py")
    commands = script.cli_commands(script.parse_args(["summary"]))
    assert [command[:2] for command in commands] == [
        ["backtest", "compare"],
        ["train", "report"],
        ["snapshot", "report"],
    ]


def test_questrade_plan_passes_the_picked_strategy_and_writes_under_reports():
    script = load_script("questrade-task.py")
    args = script.parse_args(["plan", "--strategy", "core_satellite"])
    assert script.cli_command(args) == [
        "questrade",
        "plan",
        "--strategy",
        "core_satellite",
        "--csv",
        str(script.REPO_ROOT / "reports" / "questrade-plan.csv"),
    ]
    assert script.cli_command(script.parse_args(["check"])) == ["questrade", "check"]


def test_questrade_plan_requires_a_strategy():
    """Defaulted, a task that stopped passing one would trade a book nobody chose."""
    script = load_script("questrade-task.py")
    with pytest.raises(SystemExit):
        script.parse_args(["plan"])


def test_questrade_runner_uses_uv_or_falls_back_to_the_venv(tmp_path):
    script = load_script("questrade-task.py")
    assert script.runner("uv") == ["uv", "run", "python"]
    assert script.runner(None, tmp_path) == [script.python_exe(tmp_path)] == [sys.executable]


def test_questrade_main_runs_the_cli_from_the_repo_root(monkeypatch):
    """The single-use token is rewritten in ./.env, so the working directory must be the
    checkout whose .env holds it."""
    script = load_script("questrade-task.py")
    seen = []
    monkeypatch.setattr(script.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **kwargs: seen.append((argv, kwargs)) or SimpleNamespace(returncode=3),
    )

    assert script.main(["check"]) == 3
    argv, kwargs = seen[0]
    assert argv[-4:] == ["-m", "ibkr_trader.cli", "questrade", "check"]
    assert kwargs == {"cwd": script.REPO_ROOT, "check": False}


def test_questrade_session_skips_uv(monkeypatch):
    """Another PC waits on the answer over SSH, and a `uv` sync would hold it up."""
    script = load_script("questrade-task.py")
    seen = []
    monkeypatch.setattr(script.shutil, "which", lambda _: "uv")
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **_kwargs: seen.append(argv) or SimpleNamespace(returncode=0),
    )

    assert script.main(["session"]) == 0
    assert seen == [[script.python_exe(), "-m", "ibkr_trader.cli", "questrade", "session"]]


def test_report_models_is_not_a_cli_view():
    script = load_script("report-task.py")
    with pytest.raises(ValueError, match="not a CLI view"):
        script.cli_commands(script.parse_args(["models"]))


def test_report_run_cli_keeps_going_and_returns_the_worst_code(monkeypatch):
    """A summary with no trained model still shows the backtest leaderboard."""
    script = load_script("report-task.py")
    seen = []

    def fake_run(argv, **_kwargs):
        seen.append(argv)
        return SimpleNamespace(returncode=1 if "train" in argv else 0)

    monkeypatch.setattr(script.subprocess, "run", fake_run)
    code = script.run_cli(["py"], [["backtest", "compare"], ["train", "report"], ["snapshot"]])

    assert code == 1
    assert len(seen) == 3
    assert seen[0] == ["py", "-m", "ibkr_trader.cli", "backtest", "compare"]


def test_report_newest_report_picks_the_latest_write(tmp_path):
    script = load_script("report-task.py")
    assert script.newest_report(tmp_path) is None

    old = tmp_path / "factor-report-run-3.html"
    new = tmp_path / "factor-report-run-7.html"
    old.write_text("")
    new.write_text("")
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))
    (tmp_path / "factor-report-run-9.png").write_text("")

    assert script.newest_report(tmp_path) == new


def test_report_mlflow_viewer_binds_loopback_over_the_local_store(tmp_path):
    """The file store stays the only backend; the viewer reads it and listens on
    127.0.0.1 only."""
    script = load_script("report-task.py")
    argv = script.mlflow_argv(["py"], 5003, tmp_path)

    assert argv[:4] == ["py", "-m", "mlflow", "ui"]
    assert argv[argv.index("--backend-store-uri") + 1] == tmp_path.resolve().as_uri()
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert argv[argv.index("--port") + 1] == "5003"
    assert script.MLFLOW_ENV == {"MLFLOW_ALLOW_FILE_STORE": "true"}


def test_report_models_without_a_store_says_how_to_make_one(monkeypatch, tmp_path, capsys):
    script = load_script("report-task.py")
    monkeypatch.setattr(script, "MLRUNS_DIR", tmp_path / "mlruns")
    monkeypatch.setattr(script.subprocess, "Popen", pytest.fail)

    assert script.serve_mlflow(["py"]) == 1
    assert "--track-mlflow" in capsys.readouterr().out


def test_report_free_port_skips_a_listening_one():
    script = load_script("report-task.py")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        taken = listener.getsockname()[1]
        assert script.free_port(taken, attempts=5) != taken


def test_report_falls_back_to_the_running_interpreter_without_a_venv(tmp_path):
    """Without `uv`, the venv is looked up explicitly, as VS Code's PATH is not the venv's."""
    script = load_script("report-task.py")
    assert script.python_exe(tmp_path) == sys.executable

    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "python.exe").write_text("")
    assert script.python_exe(tmp_path) == str(scripts_dir / "python.exe")


def test_report_main_runs_the_view_under_reports_and_opens_the_factor_sheet(monkeypatch, tmp_path):
    script = load_script("report-task.py")
    reports = tmp_path / "reports"
    monkeypatch.setattr(script, "REPORTS_DIR", reports)
    monkeypatch.setattr(script.shutil, "which", lambda _name: "uv")
    opened, ran = [], []
    monkeypatch.setattr(script.webbrowser, "open", opened.append)

    def fake_run_cli(prefix, commands):
        ran.append((prefix, commands))
        (reports / "factor").mkdir()
        (reports / "factor" / "factor-report-run-4.html").write_text("")
        return 0

    monkeypatch.setattr(script, "run_cli", fake_run_cli)

    assert script.main(["factor"]) == 0
    assert ran[0][0] == ["uv", "run", "--extra", "research", "python"]
    assert ran[0][1] == [["backtest", "factor-report", "--output-dir", str(reports / "factor")]]
    assert opened == [(reports / "factor" / "factor-report-run-4.html").resolve().as_uri()]


def test_report_main_opens_nothing_when_the_view_failed(monkeypatch, tmp_path):
    script = load_script("report-task.py")
    monkeypatch.setattr(script, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(script.shutil, "which", lambda _name: None)
    monkeypatch.setattr(script.webbrowser, "open", pytest.fail)
    monkeypatch.setattr(script, "run_cli", lambda _prefix, _commands: 3)

    assert script.main(["factor"]) == 3


def test_report_main_serves_mlflow_for_models_without_running_the_cli(monkeypatch):
    script = load_script("report-task.py")
    monkeypatch.setattr(script.shutil, "which", lambda _name: "uv")
    monkeypatch.setattr(script, "run_cli", pytest.fail)
    served = []
    monkeypatch.setattr(script, "serve_mlflow", lambda prefix: served.append(prefix) or 5)

    assert script.main(["models"]) == 5
    assert served == [["uv", "run", "--extra", "tracking", "python"]]


# --- ui-task.py ---------------------------------------------------------------------------


NODE = "v26.0.0"


def _frontend(tmp_path: Path, *, installed: bool, built_at: float | None, source_at: float):
    """A frontend tree; `installed` means a `node_modules` stamped by `npm ci` under NODE."""
    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    for source in (frontend / "src" / "App.tsx", frontend / "package-lock.json"):
        source.write_text("{}")
        os.utime(source, (source_at, source_at))
    if installed:
        (frontend / "node_modules").mkdir()
        assert load_script("ui-task.py").write_stamp(frontend, NODE)
    if built_at is not None:
        (frontend / "dist").mkdir()
        index = frontend / "dist" / "index.html"
        index.write_text("")
        os.utime(index, (built_at, built_at))
    return frontend


def test_ui_installs_and_builds_a_fresh_checkout(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=False, built_at=None, source_at=1_000)

    assert script.npm_steps(frontend, "npm", NODE) == [
        ["npm", "ci", "--no-fund", "--no-audit"],
        ["npm", "run", "build"],
    ]


def test_ui_rebuilds_only_when_a_source_is_newer_than_the_bundle(tmp_path):
    script = load_script("ui-task.py")
    stale = _frontend(tmp_path / "a", installed=True, built_at=1_000, source_at=2_000)
    current = _frontend(tmp_path / "b", installed=True, built_at=2_000, source_at=1_000)

    assert script.npm_steps(stale, "npm", NODE) == [["npm", "run", "build"]]
    assert script.npm_steps(current, "npm", NODE) == []


REINSTALL = [["npm", "ci", "--no-fund", "--no-audit"], ["npm", "run", "build"]]


def test_ui_keeps_an_install_whose_stamp_matches(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)

    assert not script.needs_install(frontend, NODE)
    assert script.npm_steps(frontend, "npm", NODE) == []


def test_ui_reinstalls_node_modules_left_without_a_stamp(tmp_path):
    """A tree from before the stamp, or a hand-run `npm install`: who made it is unknown."""
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)
    (frontend / script.INSTALL_STAMP).unlink()

    assert script.npm_steps(frontend, "npm", NODE) == REINSTALL


def test_ui_reinstalls_under_a_different_node_and_rebuilds_a_current_bundle(tmp_path):
    """2026-11-27: installed under Node 18.15, built under Node 26, rolldown's native
    binding was never installed. The bundle is current, and is rebuilt anyway."""
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)

    assert script.npm_steps(frontend, "npm", "v18.15.0") == REINSTALL


def test_ui_reinstalls_after_the_lockfile_changes(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)
    lock = frontend / "package-lock.json"
    lock.write_text('{"lockfileVersion": 3}')
    os.utime(lock, (1_000, 1_000))  # same mtime: the hash, not the clock, decides

    assert script.npm_steps(frontend, "npm", NODE) == REINSTALL


@pytest.mark.parametrize("stamp", ["not json {", None])
def test_ui_reinstalls_when_the_stamp_cannot_be_read(tmp_path, stamp):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)
    path = frontend / script.INSTALL_STAMP
    path.unlink()
    if stamp is None:
        path.mkdir()  # exists, but read_text raises
    else:
        path.write_text(stamp)

    assert script.npm_steps(frontend, "npm", NODE) == REINSTALL


def test_ui_reinstalls_when_the_node_version_or_lockfile_is_unknown(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)

    assert script.npm_steps(frontend, "npm", None) == REINSTALL
    (frontend / "package-lock.json").unlink()
    assert script.npm_steps(frontend, "npm", NODE) == REINSTALL
    assert script.write_stamp(frontend, NODE) is False


def test_ui_lock_hash_is_the_lockfile_sha256_or_none(tmp_path):
    script = load_script("ui-task.py")
    (tmp_path / "package-lock.json").write_bytes(b"{}")

    assert script.lock_hash(tmp_path) == hashlib.sha256(b"{}").hexdigest()
    (tmp_path / "package-lock.json").unlink()
    assert script.lock_hash(tmp_path) is None


def test_ui_install_stamp_holds_node_and_lock_or_nothing(tmp_path):
    script = load_script("ui-task.py")
    (tmp_path / "package-lock.json").write_bytes(b"{}")

    assert script.install_stamp(tmp_path, NODE) == {
        "node": NODE,
        "lock_sha256": hashlib.sha256(b"{}").hexdigest(),
    }
    assert script.install_stamp(tmp_path, None) is None
    assert script.install_stamp(tmp_path, "") is None


def test_ui_read_stamp_returns_what_write_stamp_left(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=None, source_at=1_000)

    assert script.read_stamp(frontend) == script.install_stamp(frontend, NODE)
    (frontend / script.INSTALL_STAMP).unlink()
    assert script.read_stamp(frontend) is None


def test_ui_reads_the_node_beside_npm_before_paths(tmp_path, monkeypatch):
    """Windows' npm.cmd runs the node.exe in its own folder when there is one."""
    script = load_script("ui-task.py")
    (tmp_path / "node.exe").write_text("")
    monkeypatch.setattr(script.shutil, "which", lambda _name: "C:/elsewhere/node.exe")

    assert script.node_for(str(tmp_path / "npm.cmd")) == str(tmp_path / "node.exe")
    assert script.node_for(str(tmp_path / "sub" / "npm")) == "C:/elsewhere/node.exe"


def test_ui_node_version_is_none_when_node_cannot_answer(tmp_path, monkeypatch):
    script = load_script("ui-task.py")
    monkeypatch.setattr(script.shutil, "which", lambda _name: "node")
    answers = iter(
        [
            SimpleNamespace(returncode=0, stdout="v26.0.0\n"),
            SimpleNamespace(returncode=1, stdout=""),
        ]
    )
    monkeypatch.setattr(script.subprocess, "run", lambda *_a, **_kw: next(answers))

    assert script.node_version(str(tmp_path / "npm")) == "v26.0.0"
    assert script.node_version(str(tmp_path / "npm")) is None

    def missing(*_a, **_kw):
        raise FileNotFoundError("node")

    monkeypatch.setattr(script.subprocess, "run", missing)
    assert script.node_version(str(tmp_path / "npm")) is None
    monkeypatch.setattr(script.shutil, "which", lambda _name: None)
    assert script.node_version(str(tmp_path / "npm")) is None


def test_ui_main_stamps_node_modules_after_a_successful_ci(monkeypatch, tmp_path):
    script = _ui_script(monkeypatch)
    frontend = _frontend(tmp_path, installed=False, built_at=None, source_at=1)
    monkeypatch.setattr(script, "FRONTEND", frontend)
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    monkeypatch.setattr(script, "database_url", lambda: "")

    def run(argv, **_kw):
        if argv[1:2] == ["ci"]:
            (frontend / "node_modules").mkdir()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(script.subprocess, "run", run)

    assert script.main(["--no-open"]) == 0
    assert not script.needs_install(frontend, NODE)


def _ui_script(monkeypatch):
    """ui-task.py with `node --version` answering NODE, so `main` spawns no real node."""
    script = load_script("ui-task.py")
    monkeypatch.setattr(script, "node_version", lambda _npm: NODE)
    return script


def test_ui_build_inputs_are_the_sources_and_the_build_config(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=None, source_at=1)
    (frontend / "package.json").write_text("{}")
    (frontend / "README.md").write_text("")  # not read by a build

    names = {p.name for p in script.build_inputs(frontend)}

    assert names == {"App.tsx", "package.json", "package-lock.json"}


def test_ui_falls_back_to_the_running_interpreter_without_uv_or_a_venv(tmp_path):
    script = load_script("ui-task.py")
    assert script.python_exe(tmp_path) == sys.executable
    assert script.server_prefix(None, tmp_path) == [sys.executable]


def test_ui_treats_a_config_change_as_stale(tmp_path):
    script = load_script("ui-task.py")
    frontend = _frontend(tmp_path, installed=True, built_at=2_000, source_at=1_000)
    config = frontend / "vite.config.ts"
    config.write_text("")
    os.utime(config, (3_000, 3_000))

    assert script.needs_build(frontend)


def test_ui_serves_through_uv_tied_to_its_launcher_and_passes_options():
    script = load_script("ui-task.py")
    prefix = script.server_prefix("uv")
    args = script.parse_args(["--port", "8123", "--no-open"])

    assert script.serve_argv(prefix, args, 4242) == [
        "uv",
        "run",
        "--extra",
        "ui",
        "python",
        "-m",
        "ibkr_trader.cli",
        "ui",
        "--exit-with-pid",
        "4242",
        "--port",
        "8123",
        "--no-open",
    ]
    assert script.serve_argv(["py"], script.parse_args([]), 1)[-2:] == ["--exit-with-pid", "1"]


def test_ui_main_hands_the_server_its_own_parent_pid(monkeypatch, tmp_path):
    """Under the workspace task that parent is log-wrap.py, the process a terminal close
    actually kills; the server watches it because nothing else would stop it."""
    script = _ui_script(monkeypatch)
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=True, built_at=2, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    monkeypatch.setattr(script.os, "getppid", lambda: 31337)
    monkeypatch.setattr(script, "database_url", lambda: "")
    ran = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **_kw: ran.append(argv) or SimpleNamespace(returncode=0),
    )

    assert script.main(["--no-open"]) == 0
    _db, serve = ran  # the bundle is current: no npm step
    assert serve[serve.index("--exit-with-pid") + 1] == "31337"


def test_ui_starts_the_database_before_serving(monkeypatch, tmp_path):
    """One click has to be enough: with `db` stopped the page is nothing but 503s."""
    script = _ui_script(monkeypatch)
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=True, built_at=2, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    monkeypatch.setattr(script, "database_url", lambda: "postgresql://u:p@127.0.0.1:5433/db")
    ran = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **_kw: ran.append(argv) or SimpleNamespace(returncode=0),
    )

    assert script.main(["--no-open"]) == 0
    assert ran[0] == ["docker", "compose", "up", "-d", "--wait", "db"]
    assert "ibkr_trader.cli" in ran[1]


@pytest.mark.parametrize("which", [lambda name: None if name == "docker" else name, str])
def test_ui_still_serves_without_a_database_and_says_so(monkeypatch, tmp_path, capsys, which):
    """No docker on PATH, or a compose that failed: the reports still work, so serve, and
    leave the reason in the terminal instead of a page of 503s to puzzle over."""
    script = _ui_script(monkeypatch)
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=True, built_at=2, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", which)
    monkeypatch.setattr(script, "database_url", lambda: "")
    ran = []

    def run(argv, **_kw):
        ran.append(argv)
        return SimpleNamespace(returncode=1 if argv[0] == "docker" else 0)

    monkeypatch.setattr(script.subprocess, "run", run)

    assert script.main(["--no-open"]) == 0
    assert "ibkr_trader.cli" in ran[-1]
    assert "database" in capsys.readouterr().out


def test_ui_leaves_the_local_database_alone_when_the_url_points_elsewhere(
    monkeypatch, tmp_path, capsys
):
    """A research PC reads the collector PC's database over the tailnet; starting its own
    768 MB container would serve nothing and cost the RAM the desktop is short of."""
    script = _ui_script(monkeypatch)
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=True, built_at=2, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        script, "database_url", lambda: "postgresql+psycopg://u:secret@collector.ts.net:5433/db"
    )
    ran = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **_kw: ran.append(argv) or SimpleNamespace(returncode=0),
    )

    assert script.main(["--no-open"]) == 0
    (serve,) = ran
    assert "ibkr_trader.cli" in serve
    out = capsys.readouterr().out
    assert "collector.ts.net" in out
    assert "secret" not in out


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("", True),  # Settings' default is 127.0.0.1:5433
        ("postgresql+psycopg://u:p@127.0.0.1:5433/db", True),
        ("postgresql+psycopg://u:p@localhost:5433/db", True),
        ("postgresql+psycopg://u:p@[::1]:5433/db", True),
        ("postgresql+psycopg://u:p@desktop-x.tail1.ts.net:5433/db", False),
        ("postgresql+psycopg://u:p@db:5432/db", False),  # the compose network, not this host
    ],
)
def test_database_is_local(url, local):
    assert load_script("ui-task.py").database_is_local(url) is local


def test_database_url_prefers_the_environment_then_the_env_file(tmp_path):
    script = load_script("ui-task.py")
    (tmp_path / ".env").write_text(
        '# comment\nOTHER=1\nDATABASE_URL="postgresql://u:p@file-host/db"\n', encoding="utf-8"
    )

    assert script.database_url(tmp_path, {}) == "postgresql://u:p@file-host/db"
    assert script.database_url(tmp_path, {"DATABASE_URL": "postgresql://env/db"}) == (
        "postgresql://env/db"
    )
    assert script.database_url(tmp_path / "missing", {}) == ""


def test_start_db_waits_for_the_healthcheck_from_the_compose_project(monkeypatch, tmp_path):
    """`--wait` is what makes the first page load find a ready database, and compose
    finds its file from the cwd, so both are part of the contract."""
    script = load_script("ui-task.py")
    calls = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(returncode=0),
    )

    assert script.start_db("docker", tmp_path) is True
    assert calls == [
        (["docker", "compose", "up", "-d", "--wait", "db"], {"cwd": tmp_path, "check": False})
    ]


def test_start_db_without_docker_reports_it_and_runs_nothing(monkeypatch, capsys):
    script = load_script("ui-task.py")
    monkeypatch.setattr(script.subprocess, "run", pytest.fail)

    assert script.start_db(None) is False
    assert "docker is not on PATH" in capsys.readouterr().out


def test_start_db_names_the_exit_code_when_compose_fails(monkeypatch, tmp_path, capsys):
    script = load_script("ui-task.py")
    monkeypatch.setattr(
        script.subprocess, "run", lambda _argv, **_kw: SimpleNamespace(returncode=17)
    )

    assert script.start_db("docker", tmp_path) is False
    assert "docker compose exited 17" in capsys.readouterr().out


def test_ui_stops_before_serving_when_the_build_fails(monkeypatch, tmp_path):
    script = _ui_script(monkeypatch)
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=True, built_at=None, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    ran = []
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda argv, **_kw: ran.append(argv) or SimpleNamespace(returncode=2),
    )

    assert script.main(["--no-open"]) == 2
    assert ran == [["npm", "run", "build"]]  # never reached `ibkr-trader ui`


def test_ui_without_npm_says_what_to_install(monkeypatch, tmp_path, capsys):
    script = load_script("ui-task.py")
    monkeypatch.setattr(
        script, "FRONTEND", _frontend(tmp_path, installed=False, built_at=None, source_at=1)
    )
    monkeypatch.setattr(script.shutil, "which", lambda _name: None)
    monkeypatch.setattr(script.subprocess, "run", pytest.fail)

    assert script.main([]) == 1
    assert "Node 24" in capsys.readouterr().out


def test_db_revision_passes_the_message_as_its_own_argv_element():
    """Never through a shell. A message with a quote or a `;` in it is free text from a
    VS Code prompt, and as one argv element it cannot be reinterpreted."""
    script = load_script("db-revision.py")
    argv = script.build_argv("add index; DROP TABLE orders")

    assert argv[-2:] == ["-m", "add index; DROP TABLE orders"]
    assert argv[1:5] == ["-m", "alembic", "revision", "--autogenerate"]


def test_db_revision_never_applies_the_migration():
    """It writes a file and stops. `upgrade` is a separate, deliberate act — an
    autogenerated revision has to be read first."""
    script = load_script("db-revision.py")
    assert "upgrade" not in script.build_argv("whatever")


def test_db_revision_prefers_the_environment_then_the_env_file(tmp_path):
    script = load_script("db-revision.py")
    env = {"DATABASE_URL": "postgresql://real/url"}
    assert script.database_url(env, tmp_path) == "postgresql://real/url"
    assert script.database_url({}, tmp_path) == script.DEFAULT_DATABASE_URL
    (tmp_path / ".env").write_text("DATABASE_URL='postgresql://u:p@file/db'\n", encoding="utf-8")
    assert script.database_url({}, tmp_path) == "postgresql://u:p@file/db"
    assert script.database_url(env, tmp_path) == "postgresql://real/url"
    # 5432 is taken by another local Postgres on this machine.
    assert "5433" in script.DEFAULT_DATABASE_URL


def test_db_revision_prefers_the_venv_interpreter_and_falls_back(tmp_path):
    script = load_script("db-revision.py")
    assert script.python_exe(tmp_path) == sys.executable
    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    assert script.python_exe(tmp_path) == str(venv_python)


def test_db_revision_artifact_is_headed_on_failure_and_emptied_on_success(monkeypatch, tmp_path):
    script = load_script("db-revision.py")
    artifact = tmp_path / "artifacts" / "tasks" / "db-revision.log"
    monkeypatch.setattr(script, "ARTIFACT", artifact)
    script.write_artifact(["alembic exited 1", "boom"])
    assert artifact.read_text(encoding="utf-8") == (
        "# source: scripts/db-revision.py\nalembic exited 1\nboom"
    )
    script.write_artifact([])
    assert artifact.read_text(encoding="utf-8") == ""


def test_db_revision_reports_the_generated_file_repo_relative():
    """The point of printing the path is that someone opens it."""
    script = load_script("db-revision.py")
    out = [
        "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.",
        "  Generating C:/Users/x/ibkr_trader/migrations/versions/a1b2_add_index.py ...  done",
    ]
    assert script.created_paths(out) == ["migrations/versions/a1b2_add_index.py"]


def test_db_revision_writes_a_recovery_hint_on_failure(monkeypatch, tmp_path):
    """A stopped `db` is the most likely failure and the least obvious from alembic's
    own error, which is a raw connection refusal."""
    script = load_script("db-revision.py")
    artifact = tmp_path / "db-revision.log"
    monkeypatch.setattr(script, "ARTIFACT", artifact)
    monkeypatch.setattr(script, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1, stdout="", stderr="connection to server failed\n"
        ),
    )

    assert script.main(["-m", "x"]) == 1
    log = artifact.read_text(encoding="utf-8")
    assert "docker compose up -d db" in log
    assert "connection to server failed" in log


def test_db_revision_clears_the_artifact_on_success(monkeypatch, tmp_path):
    """A stale artifact from a previous failure would misdirect the next agent."""
    script = load_script("db-revision.py")
    artifact = tmp_path / "db-revision.log"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("old failure", encoding="utf-8")
    monkeypatch.setattr(script, "ARTIFACT", artifact)
    monkeypatch.setattr(script, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=0, stdout="Generating /app/migrations/versions/x_y.py ... done\n", stderr=""
        ),
    )

    assert script.main(["-m", "x"]) == 0
    assert artifact.read_text(encoding="utf-8") == ""


def test_task_artifact_runner_records_child_failure(monkeypatch, tmp_path):
    script = load_script("task-artifact-runner.py")
    monkeypatch.setattr(
        script,
        "parse_args",
        lambda: argparse.Namespace(artifact="example", command=["-m", "fake_command"]),
    )
    monkeypatch.setattr(script.pathlib.Path, "resolve", lambda _self: tmp_path / "scripts" / "x")
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=9, stdout="child output\n", stderr="child error\n"
        ),
    )

    assert script.main() == 9
    log = (tmp_path / "artifacts" / "tasks" / "example.log").read_text(encoding="utf-8")
    assert "exit_code: 9" in log
    assert "===== stdout =====\nchild output" in log
    assert "===== stderr =====\nchild error" in log

"""The tidy job formats exactly what the PR gate's `Ruff format` step checks.

`scripts/tidy-main.py` formats main after a merge with the fixers listed in
`.pre-commit-config.yaml`, and nothing else formats a merged change. With no formatter in
that file, every unformatted merge left main red at the gate until a fixer was sent.
"""

import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
FORMAT = "ruff format"


def format_hooks(config: dict) -> list[dict]:
    """Every hook that rewrites files with ``ruff format``."""
    hooks = [hook for repo in config["repos"] for hook in repo["hooks"]]
    return [
        hook
        for hook in hooks
        if FORMAT in hook.get("entry", "") and "--check" not in hook.get("entry", "")
    ]


def gate_directories(workflow: str) -> list[str]:
    """The directories the gate's ``ruff format --check`` step names."""
    found = re.search(r"run: uv run ruff format --check (.+)", workflow)
    return found[1].split() if found else []


def test_the_formatter_covers_what_the_gate_checks_and_no_vendored_script():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    gate = (ROOT / ".github" / "workflows" / "pr-gate.yml").read_text(encoding="utf-8")
    directories = gate_directories(gate)
    assert directories, "pr-gate.yml no longer checks formatting; update this test with it"

    hooks = format_hooks(config)
    assert len(hooks) == 1, "tidy-main.py formats only what .pre-commit-config.yaml lists"
    files = re.compile(hooks[0]["files"])
    missed = [name for name in directories if not files.search(f"{name}/module.py")]
    assert not missed, f"the gate checks {missed}, which the formatter hook never rewrites"
    assert not files.search("scripts/ship.py"), "a rewritten vendored file is devkit drift"


def test_a_check_only_hook_is_not_a_formatter():
    config = {"repos": [{"hooks": [{"id": "x", "entry": "ruff format --check"}, {"id": "y"}]}]}
    assert format_hooks(config) == []


def test_gate_directories_is_empty_without_the_step():
    assert gate_directories("run: uv run ruff check src tests\n") == []

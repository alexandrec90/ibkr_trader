"""Every place that names a runtime or a service image names the same one.

The Python and Node versions are each pinned in several files that no tool moves together,
and the PR Gate's ``E2E`` job repeats docker-compose.yml's ``db`` image, which Dependabot
bumps in the compose file alone. One left behind means the gate tests a version that is
not the one deployed.
"""

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _only(pattern: str, relative: str) -> str:
    """The one value `pattern` captures in a file, however many times it is spelled."""
    found = set(re.findall(pattern, (ROOT / relative).read_text(encoding="utf-8"), re.MULTILINE))
    assert len(found) == 1, f"{relative}: expected one value for {pattern!r}, found {found}"
    return found.pop()


def test_python_is_pinned_to_one_version():
    pinned = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert _only(r"^FROM python:([\d.]+)", "Dockerfile") == pinned
    assert _only(r'python-version: "([\d.]+)"', ".github/workflows/pr-gate.yml") == pinned


def test_node_types_follow_the_gate_node():
    node = _only(r'node-version: "(\d+)"', ".github/workflows/pr-gate.yml")
    manifest = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    assert manifest["devDependencies"]["@types/node"].lstrip("^").split(".")[0] == node
    assert lock["packages"]["node_modules/@types/node"]["version"].split(".")[0] == node


def test_e2e_job_runs_the_compose_database_image():
    image = r"image: (?:mirror\.gcr\.io/)?(timescale/timescaledb:\S+)"
    assert _only(image, ".github/workflows/pr-gate.yml") == _only(image, "docker-compose.yml")

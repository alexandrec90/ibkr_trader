"""`checks/db_memory_cap.py`, the measure behind `checks/db-memory-cap-desktop-ml5f3pj.toml`."""

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "checks" / "db_memory_cap.py"
spec = importlib.util.spec_from_file_location("db_memory_cap_check", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

SECRET = "not-for-the-log"  # noqa: S105 - a fake, asserted absent from the output


def stand_in(cap, limit):
    service = {"environment": {"POSTGRES_PASSWORD": SECRET}}
    if limit:
        service["mem_limit"] = limit
    resolved = json.dumps({"services": {"db": service}}) if limit is not None else ""
    return lambda argv: cap if argv[0] == "inspect" else resolved


@pytest.mark.parametrize(
    ("cap", "limit", "printed"),
    [
        ("1610612736", "1610612736", ["db_cap_mib = 1536", "off_by_mib = 0"]),
        ("1610612736", "805306368", ["db_cap_mib = 1536", "off_by_mib = 768"]),
        ("0", "", ["db_cap_mib = 0", "off_by_mib = 0"]),
        ("1610612736", None, ["db_cap_mib = 1536"]),
        ("", "805306368", []),
    ],
)
def test_the_running_cap_is_held_against_the_settings(capsys, cap, limit, printed):
    assert check.main(["C:/checkout"], stand_in(cap, limit)) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == printed
    assert SECRET not in out


def test_every_bound_is_measured():
    path = REPO_ROOT / "checks" / "db-memory-cap-desktop-ml5f3pj.toml"
    declared = tomllib.loads(path.read_text("utf-8"))
    printed = {row.split(" = ")[0] for row in check.rows(stand_in("1", "1"), ".")}
    assert set(declared["measure"]) == printed
    assert declared["needs"] == [check.DB]

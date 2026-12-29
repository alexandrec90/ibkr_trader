"""`checks/open_universe.py`, the measure behind `checks/open-universe.toml`."""

import importlib.util
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
spec = importlib.util.spec_from_file_location("open_universe", CHECKS / "open_universe.py")
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def test_only_names_nobody_typed_count(tmp_path, capsys):
    (tmp_path / "tickers-yahoo.txt").write_text("# T.TO is Telus\nRY.TO\naapl\n", encoding="utf-8")
    assert check.typed(tmp_path) == {"RY.TO", "AAPL"}

    assert check.main([str(tmp_path)], lambda: ["RY.TO", "AAPL", "T.TO", "TSM", "ASML", "NOK"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "names_nobody_typed = 4",
        "canadian_percent_of_them = 25.0",
    ]


def test_the_static_list_the_owner_asked_about_fails():
    assert check.judge(["RY.TO"], {"RY.TO"}) == {
        "names_nobody_typed": 0,
        "canadian_percent_of_them": 0.0,
    }


def test_every_measure_printed_is_bounded():
    bounds = tomllib.loads((CHECKS / "open-universe.toml").read_text(encoding="utf-8"))
    assert set(bounds["measure"]) == set(check.judge([], set()))
    assert bounds["case"] in bounds["measure"]


def test_a_database_that_does_not_answer_is_an_error_not_a_zero(monkeypatch):
    class Done:
        returncode, stdout, stderr = 1, "", "No such container"

    monkeypatch.setattr(check.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(SystemExit, match="No such container"):
        check.database()

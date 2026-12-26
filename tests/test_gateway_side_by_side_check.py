"""`checks/gateway_side_by_side.py`: whether two sessions open at once are told apart."""

import importlib
import tomllib
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
PAPER = "INFO:ib_async.client:Connecting to ib-gateway:4004 with clientId 1..."
PROBE = PAPER.replace("clientId 1.", "clientId 99.")
COMPLETED = "INFO:ib_async.ib:Synchronization complete"
PAPER_FAILED = "ERROR:ibkr_trader.scheduler:scheduled job 'paper' failed"


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(CHECKS))
    return importlib.import_module("gateway_side_by_side")


def closed(duration: str) -> str:
    return (
        "INFO:ib_async.ib:Disconnecting from ib-gateway:4004, 117 B sent in 8 messages, "
        f"126 B received in 9 messages, session time {duration}s."
    )


def log(*lines: str) -> str:
    """The lines a second apart, from the open."""
    return "".join(
        f"2026-12-28T15:00:{second:02}.123456789Z {text}\n" for second, text in enumerate(lines)
    )


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        # The probe inside paper's session, both good.
        ((PAPER, PROBE, COMPLETED, closed("2.00 "), COMPLETED, closed("5.00 ")), (1, 0, 0)),
        # Paper's job then fails: its session is not answered, and nothing is misread.
        ((PROBE, PAPER, COMPLETED, closed("3.00 "), closed("3.00 "), PAPER_FAILED), (1, 0, 0)),
        # One after the other is no pair.
        ((PAPER, COMPLETED, closed("2.00 "), PROBE, COMPLETED, closed("2.00 ")), (0, 0, 0)),
        # A session opened before the part of the log that was read.
        ((closed("30.0 "), PROBE, COMPLETED, closed("950 m")), (0, 0, 0)),
        # Two sessions of one job, which the reading cannot hold apart.
        ((PAPER, PAPER, COMPLETED, closed("2.00 "), closed("4.00 ")), (1, 1, 0)),
        # A completed connection worded another way.
        ((PAPER, "INFO:ib_async.ib:Synchronized", closed("2.00 ")), (0, 0, 1)),
        ((), (0, 0, 0)),
    ],
)
def test_measures(check, lines, expected):
    assert tuple(check.measures(log(*lines)).values()) == expected


PROBE_FAILED = PAPER_FAILED.replace("paper", "gateway")
REFUSED = "ERROR:ib_async.client:API connection failed: TimeoutError()"


def timed(*lines: tuple[int, str]) -> str:
    """The lines, each at so many milliseconds from the open."""
    return "".join(
        f"2026-12-28T15:00:{ms // 1000:02}.{ms % 1000:03}456789Z {text}\n" for ms, text in lines
    )


# Two sessions of one instant: the line that closes one does not say which, and the time it
# gives points at the other here. What the failed job logged last does.
@pytest.mark.parametrize(
    ("lines", "expected", "answered"),
    [
        # As robo QA of #289 saw it: paper's database fails beside a good probe.
        (
            [
                (0, PROBE),
                (4, PAPER),
                (315, COMPLETED),
                (316, closed("319 m")),
                (318, PAPER_FAILED),
                (709, COMPLETED),
                (709, closed("708 m")),
            ],
            (1, 0, 0),
            [True, False],
        ),
        # A gateway on the wrong account fails both.
        (
            [
                (0, PROBE),
                (3, PAPER),
                (314, COMPLETED),
                (314, closed("314 m")),
                (314, PAPER_FAILED),
                (711, COMPLETED),
                (711, closed("712 m")),
                (716, PROBE_FAILED),
            ],
            (1, 0, 0),
            [False, False],
        ),
        # Paper's connection hangs beside a good probe, whose closing it had been given.
        (
            [
                (0, PAPER),
                (4, PROBE),
                (510, COMPLETED),
                (511, closed("511 m")),
                (15020, REFUSED),
                (15022, PAPER_FAILED),
            ],
            (0, 0, 0),
            [False, True],
        ),
        # Paper loses its connection long after the probe closed: that closing stays.
        (
            [
                (0, PROBE),
                (4, PAPER),
                (300, COMPLETED),
                (301, closed("301 m")),
                (9000, PAPER_FAILED),
            ],
            (0, 0, 0),
            [True, False],
        ),
    ],
)
def test_a_failed_job_takes_back_its_own_session_only(check, lines, expected, answered):
    text = timed(*lines)
    assert tuple(check.measures(text).values()) == expected
    assert [one for _, one, _ in check.answers.judged(text)] == answered
    # Every pair here is one with a failure.
    assert check.measures(text, failed_only=True) == check.measures(text)


def test_a_pair_in_which_no_job_failed_is_not_the_failed_case(check, tmp_path, capsys):
    """Such a pair read the same before a failed job got its own closing line (#290)."""
    good = [(0, PROBE), (4, PAPER), (315, COMPLETED), (316, closed("312 m"))]
    good += [(709, COMPLETED), (709, closed("708 m"))]
    later = [(9000, PAPER), (9001, PAPER_FAILED)]
    text = timed(*good, *later)
    assert check.measures(text)["side_by_side"] == 1
    path = tmp_path / "app.log"
    path.write_text(text, encoding="utf-8")
    assert check.main([str(path), "failed"]) == 0
    assert "side_by_side = 0" in capsys.readouterr().out.splitlines()


def test_the_check_of_a_failing_job_waits_for_one():
    name = "side-by-side-sessions-in-real-app-log.toml"
    declared = tomllib.loads((CHECKS / name).read_text(encoding="utf-8"))
    assert declared["run"][-1].endswith(' "{work}\\app.log" failed')


def test_main_prints_each_measure_the_check_bounds(check, tmp_path, capsys):
    path = tmp_path / "app.log"
    path.write_text(log(PAPER, COMPLETED, closed("2.00 ")), encoding="utf-8")
    assert check.main([str(path)]) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    declared = tomllib.loads(
        (CHECKS / "gateway-probe-and-paper-told-apart.toml").read_text(encoding="utf-8")
    )
    assert set(declared["measure"]) <= printed
    assert declared["case"] in declared["measure"]

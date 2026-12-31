"""Tests for `scripts/db-major.py`, which carries the database onto a new PostgreSQL major.

No Docker: `FakeDocker` keeps volumes and containers in memory and answers each command the
way the real one does, so what is asserted is the state a run leaves behind -- above all
that no way of failing loses the old volume or leaves the old version stopped.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("db_major", ROOT / "scripts" / "db-major.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


major = load()
SUNDAY = datetime(2026, 12, 27, 15, 0, tzinfo=UTC)
OLD, NEW = major.OLD_VOLUME, major.NEW_VOLUME
SECRET = "not-for-the-record"  # noqa: S105 - a fake, asserted absent from the output


class FakeDocker:
    """Volumes as `{name: {"label", "ready", "old"}}`, containers as `{name: {...}}`."""

    def __init__(self, **options):
        self.volumes = {OLD: {"label": "", "ready": False, "old": True}}
        self.containers = {
            "db1": {"service": "db", "volume": OLD, "up": True},
            "app1": {"service": "app", "volume": "", "up": True},
        }
        self.restored_rows = "2|77"
        self.fail = None  # a word; the first command holding it fails
        self.restore_stderr = 'pg_restore: error: extension "timescaledb" already exists'
        self.behind = ""
        self.probe = "1|18"
        self.memory = "805306368"
        self.calls: list[list[str]] = []
        self.compose_files: list[list[str]] = []
        self.__dict__.update(options)

    def __call__(self, argv, _timeout, stdin=None, env=None):
        self.calls.append([*argv, *([stdin] if stdin else [])])
        line = " ".join(self.calls[-1])
        if self.fail and self.fail in line:
            return major.Result(1, "", f"no: {self.fail}")
        answer = getattr(self, f"do_{argv[1]}")(argv[2:], stdin)
        return answer if isinstance(answer, major.Result) else major.Result(0, answer or "")

    def do_image(self, _args, _stdin):
        return "[]"

    def do_compose(self, args, _stdin):
        if "config" in args:
            env = {
                "POSTGRES_USER": "trader",
                "POSTGRES_PASSWORD": SECRET,
                "POSTGRES_DB": "ibkr_trader",
            }
            return json.dumps({"services": {"db": {"environment": env}}})
        self.compose_files.append(args)
        volume = OLD if "-f" in args else NEW
        assert volume in self.volumes, "compose would refuse: external volume not found"
        self.containers["db1"] = {"service": "db", "volume": volume, "up": True}
        return ""

    def do_volume(self, args, _stdin):
        name = args[-1]
        if args[0] == "ls":
            return "\n".join(self.volumes)
        if args[0] == "inspect":
            return self.volumes[name]["label"]
        if args[0] == "create":
            label = args[args.index("--label") + 1].partition("=")[2]
            self.volumes[name] = {"label": label, "ready": False, "old": False}
            return name
        assert args[0] == "rm"
        assert name != OLD, "the old volume must never be removed"
        assert not any(c["volume"] == name for c in self.containers.values()), "volume in use"
        del self.volumes[name]
        return name

    def do_ps(self, args, _stdin):
        wanted = [args[i + 1] for i, arg in enumerate(args) if arg == "--filter"]
        found = []
        for name, box in self.containers.items():
            facts = {
                f"volume={box['volume']}",
                f"label=com.docker.compose.service={box['service']}",
                f"label=com.docker.compose.project={major.PROJECT if box['service'] else ''}",
            }
            if set(wanted) <= facts and (box["up"] or "-a" in args):
                found.append(name)
        return "\n".join(found)

    def do_stop(self, args, _stdin):
        if args[-1] not in self.containers:
            return major.Result(1, "", "No such container")
        self.containers[args[-1]]["up"] = False
        return ""

    def do_start(self, args, _stdin):
        self.containers[args[-1]]["up"] = True
        return ""

    def do_rm(self, args, _stdin):
        return "" if self.containers.pop(args[-1], None) else major.Result(1, "", "No such")

    def do_logs(self, _args, _stdin):
        return "a log line"

    def do_inspect(self, args, _stdin):
        if "{{.HostConfig.Memory}}" in args:
            return self.memory
        return "true" if self.containers[args[-1]]["up"] else "false"

    def do_run(self, args, _stdin):
        volume = args[args.index("-v") + 1].partition(":")[0]
        if "-d" in args:
            assert not any(c["up"] and c["volume"] == volume for c in self.containers.values()), (
                "two servers on one volume"
            )
            name = args[args.index("--name") + 1]
            self.containers[name] = {"service": "", "volume": volume, "up": True}
        elif "mv" in args:
            self.volumes[volume]["ready"] = True
        elif "sh" in args:
            box = self.volumes[volume]
            return "yes" if (box["ready"] if "docker/PG" in args[-1] else box["old"]) else "no"
        return ""

    def do_exec(self, args, stdin):
        if "pg_isready" in args or "-f" in args:
            return ""
        if "pg_restore" in args:
            return major.Result(1 if self.restore_stderr else 0, "", self.restore_stderr)
        new = major.TARGET in args
        if stdin == major.TABLES_SQL:
            return "orders\nprice_bars"
        if "hashtextextended" in stdin:
            return self.restored_rows if new and "price_bars" in stdin else "2|77"
        if "json_build_object" in stdin:
            return json.dumps({"extensions": {"timescaledb": "2.32.3"}, "indexes": ["a", "b"]})
        if "pg_database_size" in stdin:
            return "1000"
        if "installed_version" in stdin:
            return self.behind
        return self.probe if "db_major_probe" in stdin else ""


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(major, "ROLLBACK_FILE", tmp_path / "logs" / "old.yml")
    monkeypatch.setattr(major, "PULL_PAUSE", 0)  # `Docker` bound the real sleep at import
    artifact = tmp_path / "logs" / "db-major.json"

    def go(docker, *argv, now=SUNDAY):
        args = [*(argv or ("migrate",)), "--backup-dir", str(tmp_path / "backup")]
        code = major.main(args, runner=docker, artifact=artifact, now=lambda: now)
        return code, json.loads(artifact.read_text(encoding="utf-8"))

    return go


def old_version_runs(docker: FakeDocker) -> bool:
    return (
        docker.volumes[OLD]["old"]
        and docker.containers["db1"] == {"service": "db", "volume": OLD, "up": True}
        and docker.containers["app1"]["up"]
        and NEW not in docker.volumes
        and major.SOURCE not in docker.containers
        and major.TARGET not in docker.containers
    )


def test_migrate_moves_the_data_and_leaves_the_old_volume_and_a_backup(run, tmp_path):
    docker = FakeDocker()
    code, report = run(docker)
    assert (code, report["state"], report["differences"]) == (0, "migrated", [])
    assert docker.volumes[NEW]["ready"] and docker.volumes[OLD]["old"]
    assert docker.containers["db1"]["volume"] == NEW and docker.containers["app1"]["up"]
    assert not {major.SOURCE, major.TARGET} & set(docker.containers)
    kept = json.loads(next((tmp_path / "backup").glob("*.json")).read_text(encoding="utf-8"))
    assert kept == report["before"] == report["after"]
    assert report["backup"].endswith("ibkr_trader-pg16-20261227T150000Z.dump")


def test_the_writer_stops_before_the_record_and_starts_after_the_new_db(run):
    docker = FakeDocker()
    run(docker)
    lines = [" ".join(call) for call in docker.calls]

    def at(text):
        return next(i for i, line in enumerate(lines) if text in line)

    order = ["240 app1", "240 db1", "hashtextextended", "pg_dump", "pg_restore", "-T", "up -d"]
    assert [at(text) for text in order] == sorted(at(text) for text in order)
    assert at("docker start app1") > at("INSERT INTO public.db_major_probe")
    dump, restore = lines[at("pg_dump")], lines[at("pg_restore")]
    assert "-pg18 pg_dump" in dump, "the newer major's tools read the older server"
    assert "-j" not in restore.split() and "--jobs" not in restore


def test_the_password_is_on_no_command_line_and_in_no_artifact(run, tmp_path, capsys):
    docker = FakeDocker()
    run(docker)
    written = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.json"))
    assert SECRET not in written + capsys.readouterr().out + str(docker.calls)
    assert SECRET not in repr(major.server_env) and SECRET not in repr(
        major.Plan("a", "b", "c", "d", tmp_path, "u", SECRET)
    )


@pytest.mark.parametrize(
    "options",
    [
        {"restored_rows": "1|77"},
        {"restored_rows": "2|78"},
        {"restore_stderr": 'pg_restore: error: relation "orders" does not exist'},
        {"probe": "1|16"},
        {"fail": "ALTER EXTENSION", "behind": "2.17.2"},
        {"fail": "pg_dump "},
        {"fail": "globals.sql"},
        {"fail": "volume create"},
        {"fail": f"--name {major.TARGET}"},
        {"fail": "post_restore"},
        {"fail": "ANALYZE"},
        {"fail": "--entrypoint mv"},
        {"fail": "--wait db_never"},
    ],
    ids=lambda o: "-".join(map(str, o.values()))[:40],
)
def test_any_failure_puts_the_old_version_back(run, options):
    if options.get("fail") == "--wait db_never":
        docker = FakeDocker()

        def refuse(args, _stdin, real=docker.do_compose):
            if "up" in args and "-f" not in args:
                return major.Result(1, "", "unhealthy")
            return real(args, _stdin)

        docker.do_compose = refuse
    else:
        docker = FakeDocker(**options)
    code, report = run(docker)
    assert (code, report["state"]) == (major.FAILED, "old-version-back"), report
    assert old_version_runs(docker)
    assert report["error"]


def test_a_changed_row_is_named(run):
    _, report = run(FakeDocker(restored_rows="1|77"))
    assert report["differences"] == ["tables.price_bars.rows: 2 -> 1"]


def test_an_interrupt_puts_the_old_version_back_and_still_ends_the_run(run, tmp_path):
    docker = FakeDocker()

    def interrupted(*_args):
        raise KeyboardInterrupt

    docker.do_exec = lambda args, stdin, real=docker.do_exec: (
        interrupted() if "pg_restore" in args else real(args, stdin)
    )
    with pytest.raises(KeyboardInterrupt):
        run(docker)
    assert old_version_runs(docker)
    assert "KeyboardInterrupt" in (tmp_path / "logs" / "db-major.json").read_text("utf-8")


def test_an_old_version_that_will_not_start_is_its_own_exit_code(run):
    code, report = run(FakeDocker(restored_rows="1|77", fail="up -d --wait db"))
    assert (code, report["state"]) == (major.STRANDED, "stranded")


def test_a_disk_without_room_stops_before_the_dump(run, monkeypatch):
    monkeypatch.setattr(major.shutil, "disk_usage", lambda _p: type("U", (), {"free": 2999})())
    docker = FakeDocker()
    code, report = run(docker)
    assert code == major.FAILED and "needs 3 times its size" in report["error"]
    assert old_version_runs(docker) and not any("pg_dump" in call for call in docker.calls)


@pytest.mark.parametrize(("cut", "code"), [(1, 0), (3, 0), (99, major.FAILED)])
def test_a_download_cut_short_is_tried_again_before_anything_stops(run, cut, code):
    """DESKTOP-ML5F3PJ went to sleep six minutes into one on 2026-12-27, which ended the run."""

    class Fresh(FakeDocker):
        pulls: list[str] = []

        def do_image(self, _args, _stdin):
            return major.Result(1, "", "No such image")

        def do_pull(self, args, _stdin):
            self.pulls = [*self.pulls, args[-1]]
            if self.pulls.count(args[-1]) <= cut:
                return major.Result(1, "", "short read: unexpected EOF")
            return args[-1]

    docker = Fresh()
    ended, report = run(docker)
    assert ended == code
    if code:
        assert "unexpected EOF" in report["error"]
        assert len(docker.pulls) == major.PULL_TRIES
        assert not any(call[1] in {"stop", "rm", "run"} for call in docker.calls)
    else:
        assert len(docker.pulls) == 2 * (cut + 1)
        assert sum("trying again" in step for step in report["steps"]) == 2 * cut


@pytest.mark.parametrize(
    ("memory", "said"),
    [
        ("1610612736", "1536 MB"),
        ("0", "none"),
        (major.Result(1, "", "No such container"), "unknown"),
    ],
)
def test_the_record_gives_the_cap_the_database_really_has(run, memory, said):
    """DESKTOP-ML5F3PJ's was reported on 2026-12-27 as compose's default, half of it."""
    code, report = run(FakeDocker(memory=memory))
    assert code == 0 and report["state"] == "migrated"
    assert report["steps"][-1].endswith(f"db's memory cap on this PC: {said}")


def test_a_second_run_changes_nothing_and_keeps_the_first_record(run):
    docker = FakeDocker()
    _, first = run(docker)
    before = len(docker.calls)
    code, second = run(docker)
    assert code == 0 and second == first
    assert not any(call[1] in {"stop", "rm", "start"} for call in docker.calls[before:])


def test_a_pc_without_the_old_volume_has_nothing_to_carry(run):
    docker = FakeDocker(volumes={}, containers={})
    code, report = run(docker)
    assert (code, report["state"], docker.volumes) == (0, "no-old-data", {})


@pytest.mark.parametrize(
    ("options", "code", "said"),
    [
        ({}, 1, "db-major.py migrate"),
        ({"volumes": {}, "containers": {}}, 0, "nothing to carry over"),
        ({"fail": "volume ls"}, 1, "listing the volumes failed"),  # Docker is not running
    ],
)
def test_check_fails_only_where_a_carry_over_is_owed(tmp_path, capsys, options, code, said):
    docker, artifact = FakeDocker(**options), tmp_path / "db-major.json"
    assert major.main(["check"], runner=docker, artifact=artifact) == code
    assert said in capsys.readouterr().out
    assert not artifact.exists(), "it would replace the migration's own record"
    assert {call[1] for call in docker.calls} == {"volume"}, "it reads, and pulls no image"


def test_check_tells_a_finished_copy_from_one_cut_short(run, tmp_path):
    docker = FakeDocker()
    docker.volumes[NEW] = {"label": "filling", "ready": False, "old": False}
    assert major.main(["check"], runner=docker, artifact=tmp_path / "none.json") == 1
    assert run(docker)[0] == 0
    before = len(docker.calls)
    assert major.main(["check"], runner=docker, artifact=tmp_path / "none.json") == 0
    assert not any(call[1] in {"stop", "rm", "start"} for call in docker.calls[before:])


@pytest.mark.parametrize(
    ("record", "code"),
    [
        ({"state": "migrated", "old_volume": OLD, "new_volume": NEW}, 0),
        ({"state": "old-version-back", "old_volume": OLD, "new_volume": NEW}, 1),
        ({"state": "migrated", "old_volume": "copy16", "new_volume": "copy18"}, 1),  # rehearsed
    ],
)
def test_check_trusts_a_finished_moves_record_while_docker_is_stopped(tmp_path, record, code):
    artifact = tmp_path / "db-major.json"
    artifact.write_text(json.dumps(record), encoding="utf-8")
    docker = FakeDocker(fail="volume ls")
    assert major.main(["check"], runner=docker, artifact=artifact) == code
    assert json.loads(artifact.read_text(encoding="utf-8")) == record


def test_a_missing_or_broken_record_proves_nothing_and_check_asks_docker(tmp_path):
    artifact = tmp_path / "db-major.json"
    assert not major.recorded_as_moved(artifact, OLD, NEW)
    artifact.write_text("{ cut sh", encoding="utf-8")
    assert not major.recorded_as_moved(artifact, OLD, NEW)
    fake = FakeDocker()
    assert major.check(major.Docker(fake), OLD, NEW, artifact) == major.FAILED
    assert fake.calls


def test_an_unfinished_volume_of_its_own_is_redone_and_a_strangers_is_not(run):
    docker = FakeDocker()
    docker.volumes[NEW] = {"label": "filling", "ready": False, "old": False}
    assert run(docker)[0] == 0

    docker = FakeDocker()
    docker.volumes[NEW] = {"label": "", "ready": False, "old": False}
    code, report = run(docker)
    assert code == major.STRANDED and "not made by this script" in report["error"]
    assert NEW in docker.volumes and docker.containers["db1"]["volume"] == OLD
    assert docker.containers["db1"]["up"] and docker.containers["app1"]["up"]


@pytest.mark.parametrize(
    ("when", "trading"),
    [
        (datetime(2026, 12, 28, 14, 30, tzinfo=UTC), True),  # Monday 09:30 in New York
        (datetime(2026, 7, 6, 13, 30, tzinfo=UTC), True),  # and in summer time
        (datetime(2026, 12, 28, 20, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 28, 21, 15, tzinfo=UTC), False),
        (datetime(2026, 12, 28, 6, 0, tzinfo=UTC), False),
        (SUNDAY, False),
    ],
)
def test_it_waits_while_the_paper_loop_may_trade(run, when, trading):
    assert major.may_trade(when) is trading
    docker = FakeDocker()
    code, report = run(docker, now=when)
    if trading:
        assert (code, report["state"]) == (major.REFUSED, "refused")
        assert not any(call[1] in {"stop", "run", "volume"} for call in docker.calls)
    else:
        assert code == 0


def test_a_rehearsal_touches_no_service_and_only_the_copy(run):
    docker = FakeDocker()
    docker.volumes["copy16"] = {"label": "", "ready": False, "old": True}
    names = ["--old-volume", "copy16", "--new-volume", "copy18"]
    code, _ = run(docker, "migrate", "--rehearse", *names)
    assert code == 0 and docker.volumes["copy18"]["ready"] and NEW not in docker.volumes
    assert docker.containers["db1"]["up"] and docker.containers["app1"]["up"]
    assert docker.compose_files == []
    for wrong in ([], names[:2], names[2:]):
        code, report = run(docker, "migrate", "--rehearse", *wrong)
        assert code == major.FAILED and "rehearsal" in report["error"]


def test_init_makes_an_empty_database_only_where_there_is_none(run):
    docker = FakeDocker(volumes={}, containers={})
    code, report = run(docker, "init")
    assert (code, report["state"], docker.volumes[NEW]["ready"]) == (0, "initialised", True)
    assert run(docker, "init")[0] == 0

    docker = FakeDocker()
    code, report = run(docker, "init")
    assert code == major.FAILED and "migrate" in report["error"]
    assert NEW not in docker.volumes and docker.containers["db1"]["up"]


def test_differences_names_every_kind_of_change():
    before = {"a": {"x": 1, "gone": 2}, "l": ["p", "q"], "same": 0}
    after = {"a": {"x": 3}, "l": ["q", "r"], "same": 0}
    assert major.differences(before, after) == [
        "a.gone: 2 -> None",
        "a.x: 1 -> 3",
        "l: lost p",
        "l: gained r",
    ]
    assert major.differences(before, before) == []


def test_real_errors_drops_only_what_a_restore_always_says():
    said = 'ERROR:  role "trader" already exists\npg_restore: error: out of memory\nwarning: x'
    assert major.real_errors(said) == ["pg_restore: error: out of memory"]


def test_run_command_reports_a_missing_program_and_a_timeout():
    assert major.run_command(["no-such-program-here"], 5).returncode == 127
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert major.run_command(slow, 0.5).returncode == 124
    echo = [sys.executable, "-c", "import os,sys; print(os.environ['A'] + sys.stdin.read())"]
    assert major.run_command(echo, 30, stdin="b", env={"A": "a"}).stdout.strip() == "ab"


# --- the compose file it works with -----------------------------------------------


def compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_compose_and_the_script_agree_on_the_volume_and_the_folder():
    db, volumes = compose()["services"]["db"], compose()["volumes"]
    old, new = major.images((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert db["image"] == new and old == re.sub(r"-pg\d+$", f"-pg{major.OLD_MAJOR}", new)
    assert db["volumes"] == [f"pgdata18:{major.NEW_MOUNT}"]
    # External: `up` on a PC that was never migrated stops, instead of making it empty.
    assert volumes["pgdata18"] == {"name": major.NEW_VOLUME, "external": True}
    with pytest.raises(major.MajorError):
        major.images("image: timescale/timescaledb:2.32.3-pg19")


def test_a_working_server_is_unreachable_capped_and_only_the_new_one_fills_apart(tmp_path):
    plan = major.Plan(OLD, NEW, "img16", "img18", tmp_path, "u", SECRET, memory="1g")
    old = major.server_argv(plan, major.SOURCE, OLD, major.OLD_MOUNT, "img16")
    new = major.server_argv(plan, major.TARGET, NEW, major.NEW_MOUNT, "img18")
    for argv in (old, new):
        assert argv[argv.index("--network") + 1] == "none" and "-p" not in argv
        assert argv[argv.index("--memory") + 1] == argv[argv.index("--memory-swap") + 1] == "1g"
        # A compression policy firing between the two records would read as a difference.
        assert "timescaledb.max_background_workers=0" in argv
    assert f"PGDATA={major.FILLING_DIR}" in new and not any("PGDATA" in arg for arg in old)


def test_the_plan_takes_the_login_and_images_compose_resolves(tmp_path):
    args = major.parse_args(["migrate", "--backup-dir", str(tmp_path)])
    plan = major.build_plan(args, major.Docker(FakeDocker()))
    assert (plan.old_volume, plan.new_volume, plan.rehearse) == (OLD, NEW, False)
    assert (plan.user, plan.password, plan.database) == ("trader", SECRET, "ibkr_trader")
    assert (plan.old_image, plan.new_image) == major.images(f"image: {plan.new_image}")
    with pytest.raises(SystemExit):
        major.parse_args(["drop"])


def test_a_record_of_no_tables_is_a_failure_not_an_empty_match(tmp_path):
    """Two servers that both hold nothing would otherwise compare equal."""
    plan = major.Plan(OLD, NEW, "img16", "img18", tmp_path, "u", SECRET)
    held = major.record(major.Docker(FakeDocker()), major.SOURCE, plan)
    assert held["tables"]["price_bars"] == {"rows": 2, "hash": "77"}
    with pytest.raises(major.MajorError, match="holds no tables"):
        major.record(major.Docker(lambda *_a, **_k: major.Result(0, "")), major.SOURCE, plan)


def test_a_server_that_dies_while_starting_is_reported_with_its_log(tmp_path):
    def dead(argv, _timeout, **_more):
        said = {"inspect": major.Result(0, "false"), "logs": major.Result(0, "", "out of disk")}
        return said.get(argv[1], major.Result(1, ""))

    plan, slept = major.Plan(OLD, NEW, "a", "b", tmp_path, "u", SECRET), []
    with pytest.raises(major.MajorError, match="out of disk"):
        major.Docker(dead, slept.append).wait_ready(major.TARGET, plan)
    assert slept == []


def test_a_refused_migration_stops_nothing(tmp_path):
    docker = FakeDocker()
    plan = major.build_plan(major.parse_args(["migrate"]), major.Docker(docker))
    monday = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    migration = major.Migration(plan, major.Docker(docker), now=lambda: monday)
    with pytest.raises(major.Refused):
        migration.migrate()
    assert docker.containers["db1"]["up"] and docker.containers["app1"]["up"]


def test_the_artifact_is_written_where_no_folder_is_yet(tmp_path):
    path = tmp_path / "logs" / "a.json"
    major.write_artifact(path, {"state": "failed"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"state": "failed"}


def test_the_db_service_never_initialises_an_empty_database():
    entrypoint = compose()["services"]["db"]["entrypoint"]
    assert entrypoint[:2] == ["sh", "-c"] and entrypoint[-1] == "--"
    guard = entrypoint[2]
    assert guard.index("PG_VERSION") < guard.index("exit 1") < guard.index("exec docker-entry")
    assert 'exec docker-entrypoint.sh "$$@"' in guard and "db-major.py migrate" in guard


def test_the_way_back_runs_the_old_image_on_the_old_volume(tmp_path):
    text = major.rollback_compose(major.Plan("vol", "n", "img16", "i", tmp_path, "u", SECRET))
    loaded = yaml.safe_load(re.sub(r"!override ?", "", text))
    db = loaded["services"]["db"]
    assert db["image"] == "img16" and db["volumes"] == [f"old:{major.OLD_MOUNT}"]
    assert db["entrypoint"] == ["docker-entrypoint.sh"]
    assert loaded["volumes"]["old"] == {"name": "vol", "external": True}
    assert text.count("!override") == 2 and SECRET not in text

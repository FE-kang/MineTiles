from __future__ import annotations

import json
from pathlib import Path

from conftest import make_b3dm, write_tileset
from minetiles.cli import main
from minetiles.errors import CommandError
from minetiles.release import active_release_id, verify_release
from minetiles.runner import CommandResult
from minetiles.runs import list_runs
from minetiles.tileset import validate_tileset


class CLIFakeRunner:
    def __init__(self, relative: str = "odm_3dtiles/model/tileset.json", fail: bool = False):
        self.relative = relative
        self.fail = fail
        self.commands: list[list[str]] = []

    def run(self, command, log_path, timeout):
        self.commands.append([str(item) for item in command])
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ODM log from CLI test\n", encoding="utf-8")
        if self.fail:
            raise CommandError("ODM failed in CLI test", returncode=1, log_path=log_path)
        datasets = Path(command[command.index("-v") + 1].split(":")[0])
        project_name = command[command.index("--project-path") + 2]
        tileset = datasets / project_name / self.relative
        write_tileset(tileset.parent)
        return CommandResult(tuple(command), 0, log_path, 0.1)


def add_catalog_flights(project: Path, config: Path, capsys) -> None:
    base = project / "raw-base"
    base.mkdir(parents=True)
    (base / "inside.jpg").write_bytes(b"old-inside")
    (base / "outside.jpg").write_bytes(b"old-outside")
    (base / "positions.csv").write_text(
        "filename,latitude,longitude\ninside.jpg,5,5\noutside.jpg,20,20\n", encoding="utf-8"
    )
    assert main([
        "archive-add", "--config", str(config), "--images", str(base),
        "--flight", "baseline", "--kind", "baseline",
        "--captured-at", "2026-01-01T00:00:00Z",
    ]) == 0
    flight = json.loads(capsys.readouterr().out)
    assert flight["id"] == "baseline" and flight["photo_count"] == 2

    region = project / "region.geojson"
    region.write_text(json.dumps({
        "type": "Polygon",
        "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]],
    }), encoding="utf-8")
    update = project / "raw-update"
    update.mkdir()
    (update / "new.jpg").write_bytes(b"new-inside")
    (update / "positions.csv").write_text(
        "filename,latitude,longitude\nnew.jpg,2,2\n", encoding="utf-8"
    )
    assert main([
        "--config", str(config), "archive-add", "--images", str(update),
        "--flight", "update-1", "--kind", "update", "--region", str(region),
        "--captured-at", "2026-02-01T00:00:00Z",
    ]) == 0
    capsys.readouterr()


def test_cli_init_archive_plan_build_status_logs_and_rollback(tmp_path, capsys):
    project = tmp_path / "project"
    config = project / "minetiles.toml"
    assert main(["init", "--config", str(config)]) == 0
    init_payload = json.loads(capsys.readouterr().out)
    assert Path(init_payload["config"]) == config.resolve()
    published = Path(init_payload["published"])
    runs_dir = Path(init_payload["runs"])
    assert (published / "releases").is_dir()
    assert (published / "active").is_dir()
    assert main(["init", "--config", str(config)]) == 1
    assert "already exists" in capsys.readouterr().err

    # No baseline yet: plan fails cleanly; flights is empty.
    assert main(["flights", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["plan", "--config", str(config)]) == 1
    assert "No baseline flight" in capsys.readouterr().err

    add_catalog_flights(project, config, capsys)
    assert main(["flights", "--config", str(config)]) == 0
    flights = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in flights] == ["baseline", "update-1"]

    assert main(["plan", "--config", str(config)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["included_count"] == 2 and plan["excluded_count"] == 1
    assert {(item["flight_id"], item["source"]) for item in plan["included"]} == {
        ("baseline", "outside.jpg"), ("update-1", "new.jpg")
    }
    assert plan["excluded"][0]["superseded_by"] == "update-1"

    runner = CLIFakeRunner()
    assert main(
        ["build", "--config", str(config), "--label", "v001", "--arg=--skip-3dmodel"],
        runner=runner,
    ) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome["status"] == "succeeded"
    assert outcome["release"]["release_id"] == "v001"
    assert runner.commands[0][-1] == "--skip-3dmodel"
    assert active_release_id(published) == "v001"
    verify_release(published, "v001")

    run_id = outcome["run_id"]
    assert main(["status", "--config", str(config)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["active_release"] == "v001"
    assert status["runs"][0]["run_id"] == run_id
    assert status["runs"][0]["status"] == "succeeded"
    assert status["runs"][0]["release_id"] == "v001"
    assert main(["status", "--config", str(config), "--run", run_id]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["result"]["run_id"] == run_id

    assert main(["logs", "--config", str(config), run_id, "--stage", "odm"]) == 0
    assert capsys.readouterr().out == "ODM log from CLI test\n"
    assert main(["logs", "--config", str(config), run_id, "--stage", "publish"]) == 0
    publish_log = json.loads(capsys.readouterr().out)
    assert publish_log["release_id"] == "v001"
    assert main(["logs", "--config", str(config), run_id, "--stage", "missing"]) == 1
    assert "Log not found" in capsys.readouterr().err
    assert main(["logs", "--config", str(config), "../escape"]) == 1
    assert "Invalid run id" in capsys.readouterr().err

    assert main(["list", "--config", str(config)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["release_id"] == "v001" and listed[0]["active"] is True

    assert main(["verify", "v001", "--config", str(config)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["verified"] is True and verified["release_id"] == "v001"

    # Rollback with only one release is an error and changes nothing.
    assert main(["rollback", "--config", str(config)]) == 1
    assert "No previous release" in capsys.readouterr().err
    assert active_release_id(published) == "v001"

    assert main(["build", "--config", str(config), "--label", "v002"], runner=runner) == 0
    capsys.readouterr()
    assert active_release_id(published) == "v002"
    assert main(["rollback", "--config", str(config)]) == 0
    rolled = json.loads(capsys.readouterr().out)
    assert rolled["release_id"] == "v001"
    assert rolled["previous_active"] == "v002"
    assert active_release_id(published) == "v001"
    active_entry = json.loads((published / "active" / "tileset.json").read_text())
    assert active_entry["root"]["content"]["uri"] == "../releases/v001/model.b3dm"
    assert validate_tileset(published / "active" / "tileset.json", boundary=published)["valid"]

    assert main(["rollback", "--to", "v002", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["release_id"] == "v002"
    assert active_release_id(published) == "v002"


def test_cli_publish_validate_preflight_failure_and_prune(tmp_path, capsys):
    project = tmp_path / "project"
    config = project / "minetiles.toml"
    assert main(["--config", str(config), "init"]) == 0
    capsys.readouterr()
    published = project / "data" / "published"
    assert published.is_dir()

    source = tmp_path / "built"
    write_tileset(source)
    assert main(["--config", str(config), "validate", "--tileset", str(source / "tileset.json")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["b3dm_count"] == 1

    bad = tmp_path / "bad"
    write_tileset(bad, b3dm_bytes=b"b3dm")
    assert main(["--config", str(config), "validate", "--tileset", str(bad / "tileset.json")]) == 1
    assert "shorter than its 28-byte header" in capsys.readouterr().err

    provenance = tmp_path / "source.json"
    provenance.write_text(json.dumps({"kind": "manual", "note": "cli publish"}), encoding="utf-8")
    assert main([
        "--config", str(config), "publish", "--tileset", str(source / "tileset.json"),
        "--label", "v001", "--source-manifest", str(provenance),
    ]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["release_id"] == "v001" and summary["active"] is True
    assert summary["source"]["kind"] == "manual"

    active_before = (published / "active" / "tileset.json").read_bytes()
    assert main([
        "--config", str(config), "publish", "--tileset", str(bad / "tileset.json"),
        "--label", "v002",
    ]) == 1
    assert "failed validation" in capsys.readouterr().err
    assert (published / "active" / "tileset.json").read_bytes() == active_before
    assert active_release_id(published) == "v001"

    assert main([
        "--config", str(config), "publish", "--tileset", str(source / "tileset.json"),
        "--label", "v002",
    ]) == 0
    capsys.readouterr()
    assert main([
        "--config", str(config), "publish", "--tileset", str(source / "tileset.json"),
        "--label", "v003",
    ]) == 0
    capsys.readouterr()
    assert main(["--config", str(config), "prune", "--keep", "1"]) == 0
    pruned = json.loads(capsys.readouterr().out)
    # v003 is active, v002 is the recorded previous release, so neither may be pruned.
    assert pruned["removed"] == ["v001"]
    assert sorted(path.name for path in (published / "releases").iterdir()) == ["v002", "v003"]

    assert main(["--config", str(config), "publish", "--tileset", str(tmp_path / "missing" / "tileset.json")]) == 1
    assert "not found" in capsys.readouterr().err
    assert main(["--config", str(config), "publish", "--tileset", str(source / "tileset.json"),
                 "--label", "bad/label"]) == 1
    assert "no slashes" in capsys.readouterr().err


def test_cli_build_failure_exit_code_and_no_active_change(tmp_path, capsys):
    project = tmp_path / "project"
    config = project / "minetiles.toml"
    assert main(["init", "--config", str(config)]) == 0
    capsys.readouterr()
    published = project / "data" / "published"
    runs_dir = project / "data" / "runs"
    add_catalog_flights(project, config, capsys)

    assert main(["build", "--config", str(config)], runner=CLIFakeRunner(fail=True)) == 1
    assert "ODM failed in CLI test" in capsys.readouterr().err
    assert active_release_id(published) is None
    records = list_runs(runs_dir)
    assert len(records) == 1 and records[0]["status"] == "failed"

    assert main(["status", "--config", str(config)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["active_release"] is None
    assert status["runs"][0]["status"] == "failed"
    assert status["runs"][0]["current_stage"] is None
    assert "CommandError" in status["runs"][0]["error"]

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import make_b3dm, write_config, write_tileset
from minetiles import catalog
from minetiles.config import load_settings
from minetiles.errors import CommandError, ValidationError
from minetiles.pipeline import (
    build_odm_command,
    discover_odm_tileset,
    run_catalog_build,
    run_standalone_reconstruction,
)
from minetiles.release import active_release_id, publish_release, verify_release
from minetiles.runner import CommandResult
from minetiles.runs import list_runs, load_run
from minetiles.tileset import validate_tileset


class FakeRunner:
    def __init__(self, relative: str = "odm_3dtiles/tileset.json", *, fail: bool = False,
                 invalid_output: bool = False):
        self.relative = relative
        self.fail = fail
        self.invalid_output = invalid_output
        self.calls: list[dict] = []

    def run(self, command, log_path, timeout):
        command = [str(item) for item in command]
        self.calls.append({"command": command, "log_path": Path(log_path), "timeout": timeout})
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("fake ODM output line\n", encoding="utf-8")
        if self.fail:
            log_path.write_text("fake ODM output line\nfake ODM failure\n", encoding="utf-8")
            raise CommandError("Command exited with status 7", returncode=7, log_path=log_path)
        mount = command[command.index("-v") + 1]
        datasets = Path(mount.split(":")[0])
        project_name = command[command.index("--project-path") + 2]
        project = datasets / project_name
        tileset = project / self.relative
        write_tileset(
            tileset.parent,
            b3dm_bytes=b"b3dm" if self.invalid_output else None,
        )
        return CommandResult(tuple(command), 0, log_path, 0.25)


def add_sample_catalog(settings):
    imagery = settings.imagery_dir
    base = settings.config_path.parent / "raw-base"
    base.mkdir(parents=True)
    (base / "inside.jpg").write_bytes(b"old-inside")
    (base / "outside.jpg").write_bytes(b"old-outside")
    (base / "positions.csv").write_text(
        "filename,latitude,longitude\ninside.jpg,5,5\noutside.jpg,20,20\n",
        encoding="utf-8",
    )
    catalog.add_flight(imagery, base, flight_id="baseline", kind="baseline",
                       captured_at="2026-01-01T00:00:00Z")
    region = settings.config_path.parent / "region.geojson"
    region.write_text(json.dumps({
        "type": "Polygon",
        "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]],
    }), encoding="utf-8")
    update = settings.config_path.parent / "raw-update"
    update.mkdir()
    (update / "new.jpg").write_bytes(b"new-inside")
    (update / "positions.csv").write_text(
        "filename,latitude,longitude\nnew.jpg,2,2\n", encoding="utf-8"
    )
    catalog.add_flight(imagery, update, flight_id="update-1", kind="update",
                       captured_at="2026-02-01T00:00:00Z", region_file=region)


def test_catalog_build_runs_odm_stages_validates_and_publishes(tmp_path):
    config = write_config(
        tmp_path, extra_args=("--feature-quality", "high"),
    )
    settings = load_settings(config)
    add_sample_catalog(settings)
    runner = FakeRunner(relative="odm_3dtiles/model/tileset.json")

    outcome = run_catalog_build(
        settings, runner=runner, extra_args=("--skip-3dmodel",), label="v001"
    )

    assert outcome["status"] == "succeeded"
    assert outcome["release"]["release_id"] == "v001"
    assert active_release_id(settings.published_dir) == "v001"
    assert validate_tileset(settings.published_dir / "active" / "tileset.json",
                            boundary=settings.published_dir)["b3dm_count"] == 1
    verify_release(settings.published_dir, "v001")

    run_id = outcome["run_id"]
    datasets = settings.work_dir / run_id / "datasets"
    images = datasets / "mine" / "images"
    assert sorted(path.name for path in images.iterdir()) == [
        "baseline__outside.jpg", "update-1__new.jpg"
    ]
    assert (images / "baseline__outside.jpg").read_bytes() == b"old-outside"
    # Every raw flight remains in the archive after staging and publishing.
    assert (settings.imagery_dir / "flights" / "baseline" / "photos" / "inside.jpg").read_bytes() == b"old-inside"
    assert (settings.imagery_dir / "flights" / "update-1" / "photos" / "new.jpg").read_bytes() == b"new-inside"

    call = runner.calls[0]
    command = call["command"]
    assert command[:5] == ["docker", "run", "--rm", "-v", f"{(datasets / 'mine').parent.resolve()}:/datasets"]
    assert command[5] == "opendronemap/odm:latest"
    assert command[6:] == [
        "--project-path", "/datasets", "mine", "--3d-tiles",
        "--feature-quality", "high", "--skip-3dmodel",
    ]
    assert call["log_path"] == settings.runs_dir / run_id / "logs" / "odm.log"
    assert call["log_path"].read_text() == "fake ODM output line\n"

    record = load_run(settings.runs_dir, run_id)
    assert record["status"] == "succeeded"
    assert record["kind"] == "build"
    assert record["pid"] > 0
    assert record["current_stage"] is None
    assert [(stage["name"], stage["status"]) for stage in record["stages"]] == [
        ("prepare", "succeeded"), ("odm", "succeeded"),
        ("validate", "succeeded"), ("publish", "succeeded"),
    ]
    assert record["result"]["release"]["release_id"] == "v001"
    logs = settings.runs_dir / run_id / "logs"
    assert (logs / "odm.log").is_file()
    assert json.loads((logs / "validate.log").read_text())["b3dm_count"] == 1
    assert json.loads((logs / "publish.log").read_text())["release_id"] == "v001"
    effective = json.loads((settings.work_dir / run_id / "effective-images.json").read_text())
    assert effective["included_count"] == 2
    assert effective["excluded_count"] == 1

    manifest = json.loads((settings.published_dir / "releases" / "v001" / "release.json").read_text())
    provenance = json.loads(
        (settings.published_dir / "releases" / "v001" / "provenance" / "source-manifest.json").read_text()
    )
    assert manifest["source"] == {
        "kind": "catalog-effective-images",
        "manifest": "provenance/source-manifest.json",
    }
    assert provenance["kind"] == "catalog-effective-images"
    assert [flight["id"] for flight in provenance["flights"]] == ["baseline", "update-1"]
    assert provenance["effective_images"]["included_count"] == 2


def test_catalog_build_failure_records_run_and_leaves_active_release(tmp_path):
    settings = load_settings(write_config(tmp_path))
    add_sample_catalog(settings)
    source = tmp_path / "initial"
    write_tileset(source)
    publish_release(source / "tileset.json", settings.published_dir, "v001")
    active_before = (settings.published_dir / "active" / "tileset.json").read_bytes()

    with pytest.raises(CommandError, match="status 7"):
        run_catalog_build(settings, runner=FakeRunner(fail=True), label="v002")

    assert active_release_id(settings.published_dir) == "v001"
    assert (settings.published_dir / "active" / "tileset.json").read_bytes() == active_before
    assert sorted(path.name for path in (settings.published_dir / "releases").iterdir()) == ["v001"]
    record = list_runs(settings.runs_dir)[0]
    assert record["status"] == "failed"
    assert record["error"].startswith("CommandError:")
    assert [(stage["name"], stage["status"]) for stage in record["stages"]] == [
        ("prepare", "succeeded"), ("odm", "failed")
    ]
    assert "fake ODM failure" in (settings.runs_dir / record["run_id"] / "logs" / "odm.log").read_text()


def test_catalog_build_invalid_output_fails_validation_without_publishing(tmp_path):
    settings = load_settings(write_config(tmp_path))
    add_sample_catalog(settings)
    source = tmp_path / "initial"
    write_tileset(source)
    publish_release(source / "tileset.json", settings.published_dir, "v001")

    with pytest.raises(ValidationError, match="shorter than its 28-byte header"):
        run_catalog_build(settings, runner=FakeRunner(invalid_output=True), label="v002")

    assert active_release_id(settings.published_dir) == "v001"
    assert sorted(path.name for path in (settings.published_dir / "releases").iterdir()) == ["v001"]
    record = list_runs(settings.runs_dir)[0]
    assert record["status"] == "failed"
    assert [(stage["name"], stage["status"]) for stage in record["stages"]] == [
        ("prepare", "succeeded"), ("odm", "succeeded"), ("validate", "failed")
    ]


def test_catalog_build_without_publish_keeps_tileset_in_work_directory(tmp_path):
    settings = load_settings(write_config(tmp_path))
    add_sample_catalog(settings)
    runner = FakeRunner()

    outcome = run_catalog_build(settings, publish=False, runner=runner)

    assert outcome["release"] is None
    assert active_release_id(settings.published_dir) is None
    assert not (settings.published_dir / "active" / "tileset.json").exists()
    tileset = Path(outcome["tileset"])
    assert tileset.is_file()
    assert tileset.is_relative_to(settings.work_dir / outcome["run_id"])
    assert validate_tileset(tileset)["valid"]
    record = load_run(settings.runs_dir, outcome["run_id"])
    assert record["status"] == "succeeded"
    assert [stage["name"] for stage in record["stages"]] == ["prepare", "odm", "validate"]


def test_standalone_reconstruction_stages_direct_images_and_can_publish(tmp_path):
    settings = load_settings(write_config(tmp_path))
    images = tmp_path / "images"
    (images / "sub").mkdir(parents=True)
    (images / "a.jpg").write_bytes(b"a")
    (images / "sub" / "b.JPG").write_bytes(b"b")
    (images / "notes.txt").write_text("ignored", encoding="utf-8")
    runner = FakeRunner(relative="odm_3d_tiles/model/tileset.json")

    outcome = run_standalone_reconstruction(
        settings, images, publish=True, label="standalone-1", runner=runner,
        extra_args=("--fast-orthophoto",),
    )

    assert outcome["release"]["release_id"] == "standalone-1"
    assert active_release_id(settings.published_dir) == "standalone-1"
    staged = settings.work_dir / outcome["run_id"] / "datasets" / "mine" / "images"
    assert sorted(path.name for path in staged.iterdir()) == ["a.jpg", "sub__b.JPG"]
    assert (staged / "a.jpg").read_bytes() == b"a"
    assert (staged / "sub__b.JPG").read_bytes() == b"b"
    assert runner.calls[0]["command"][-2:] == ["--3d-tiles", "--fast-orthophoto"]
    manifest = json.loads(
        (settings.published_dir / "releases" / "standalone-1" / "provenance" / "source-manifest.json").read_text()
    )
    assert manifest["kind"] == "image-directory"
    assert manifest["images"]["included_count"] == 2
    assert load_run(settings.runs_dir, outcome["run_id"])["kind"] == "reconstruct"


def test_standalone_reconstruction_rejects_empty_directory(tmp_path):
    settings = load_settings(write_config(tmp_path))
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValidationError, match="No supported images"):
        run_standalone_reconstruction(settings, empty, runner=FakeRunner())
    record = list_runs(settings.runs_dir)[0]
    assert record["status"] == "failed"
    assert record["stages"][0]["name"] == "prepare"
    assert record["stages"][0]["status"] == "failed"


def test_build_odm_command_docker_and_local_modes(tmp_path):
    config = write_config(tmp_path, docker_user="1000:1000", extra_args=("--fast-orthophoto",))
    settings = load_settings(config)
    datasets = tmp_path / "datasets"
    docker = build_odm_command(settings, datasets, ["--skip-3dmodel"])
    assert docker == [
        "docker", "run", "--rm", "--user", "1000:1000",
        "-v", f"{datasets.resolve()}:/datasets",
        "opendronemap/odm:latest", "--project-path", "/datasets", "mine",
        "--3d-tiles", "--fast-orthophoto", "--skip-3dmodel",
    ]
    local_settings = replace(
        settings,
        odm=replace(settings.odm, mode="local", local_executable="/opt/odm/run.py"),
    )
    local = build_odm_command(local_settings, datasets, ())
    assert local == [
        "/opt/odm/run.py", "--project-path", str(datasets.resolve()), "mine",
        "--3d-tiles", "--fast-orthophoto",
    ]


def test_discover_odm_tileset_known_fallback_and_ambiguous(tmp_path):
    project = tmp_path / "project"
    # Root layout takes precedence when both root and model candidates exist.
    root_layout = write_tileset(project / "odm_3dtiles")
    write_tileset(project / "odm_3dtiles" / "model")
    assert discover_odm_tileset(project) == root_layout

    fallback_project = tmp_path / "fallback"
    fallback = write_tileset(fallback_project / "custom" / "export")
    assert discover_odm_tileset(fallback_project) == fallback

    ambiguous_project = tmp_path / "ambiguous"
    write_tileset(ambiguous_project / "one")
    write_tileset(ambiguous_project / "two")
    with pytest.raises(ValidationError, match="Multiple ambiguous"):
        discover_odm_tileset(ambiguous_project)

    with pytest.raises(ValidationError, match="output directory not found"):
        discover_odm_tileset(tmp_path / "missing-project")
    empty_project = tmp_path / "empty-project"
    empty_project.mkdir()
    with pytest.raises(ValidationError, match="did not produce"):
        discover_odm_tileset(empty_project)

from __future__ import annotations

import hashlib
import json

import pytest

from conftest import tile_document, write_tileset
from minetiles.errors import PublishError
from minetiles.release import (
    active_release_id,
    list_releases,
    next_release_id,
    prune_releases,
    publish_release,
    read_state,
    rollback_release,
    verify_release,
)
from minetiles.tileset import validate_tileset


def test_next_release_id_counts_versioned_directories_only(tmp_path):
    (tmp_path / "v001-test").mkdir()
    (tmp_path / "v007").mkdir()
    (tmp_path / "v010-20260101T000000Z").mkdir()
    (tmp_path / "archive").mkdir()
    (tmp_path / "vX").mkdir()
    (tmp_path / "file-v099").write_text("x", encoding="utf-8")

    release_id = next_release_id(tmp_path)

    assert release_id.startswith("v011-")


def test_publish_creates_immutable_release_and_rewrites_active_entry(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source, children=[{
        "boundingVolume": {"sphere": [0, 0, 0, 1]},
        "geometricError": 0,
        "content": {"uri": "child.b3dm"},
    }])
    (source / "child.b3dm").write_bytes((source / "model.b3dm").read_bytes())
    source_manifest = {"kind": "test-source", "included_count": 1}

    manifest = publish_release(source / "tileset.json", published, "v001", source_manifest)

    release = published / "releases" / "v001"
    assert manifest["release_id"] == "v001"
    assert manifest["source"] == {"kind": "test-source", "manifest": "provenance/source-manifest.json"}
    assert json.loads((release / "provenance" / "source-manifest.json").read_text()) == source_manifest
    listed_paths = {record["path"] for record in manifest["files"]}
    assert listed_paths == {"tileset.json", "model.b3dm", "child.b3dm", "provenance/source-manifest.json"}
    for record in manifest["files"]:
        data = (release / record["path"]).read_bytes()
        assert record["size"] == len(data)
        assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert json.loads((release / "release.json").read_text()) == manifest

    active_tileset = json.loads((published / "active" / "tileset.json").read_text())
    assert active_tileset["root"]["content"]["uri"] == "../releases/v001/model.b3dm"
    assert active_tileset["root"]["children"][0]["content"]["uri"] == "../releases/v001/child.b3dm"
    assert json.loads((published / "active" / "release.json").read_text())["release_id"] == "v001"
    assert active_release_id(published) == "v001"
    assert read_state(published)["active"] == "v001"
    assert read_state(published)["previous"] is None
    assert validate_tileset(published / "active" / "tileset.json", boundary=published)["b3dm_count"] == 2
    assert verify_release(published, "v001")["release_id"] == "v001"
    # Source directory is untouched and remains an unmanaged build output.
    assert json.loads((source / "tileset.json").read_text())["root"]["content"]["uri"] == "model.b3dm"


def test_publish_auto_ids_and_list_marks_active(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    (published / "releases").mkdir(parents=True)
    (published / "releases" / "v001-test").mkdir()

    first = publish_release(source / "tileset.json", published)
    second = publish_release(source / "tileset.json", published)

    assert first["release_id"].startswith("v002-")
    assert second["release_id"].startswith("v003-")
    assert active_release_id(published) == second["release_id"]
    assert read_state(published)["previous"] == first["release_id"]
    items = list_releases(published)
    assert [(item["release_id"], item["active"]) for item in items] == [
        (second["release_id"], True), (first["release_id"], False)
    ]
    assert validate_tileset(published / "active" / "tileset.json", boundary=published)["valid"]


def test_failed_publish_leaves_active_entry_and_releases_unchanged(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    first = publish_release(source / "tileset.json", published, "v001")
    active_before = (published / "active" / "tileset.json").read_bytes()

    bad_source = tmp_path / "bad"
    write_tileset(bad_source, b3dm_bytes=b"b3dm")
    with pytest.raises(PublishError, match="failed validation"):
        publish_release(bad_source / "tileset.json", published, "v002")

    assert (published / "active" / "tileset.json").read_bytes() == active_before
    assert active_release_id(published) == "v001"
    assert read_state(published)["previous"] is None
    assert not (published / "releases" / "v002").exists()
    assert not list((published / "releases").glob(".staging-*"))

    with pytest.raises(PublishError, match="already exists"):
        publish_release(source / "tileset.json", published, "v001")
    assert (published / "active" / "tileset.json").read_bytes() == active_before
    assert json.loads((published / "releases" / "v001" / "release.json").read_text()) == first


def test_publish_rejects_managed_source_and_path_labels(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    publish_release(source / "tileset.json", published, "v001")

    with pytest.raises(PublishError, match="must not contain"):
        publish_release(published / "releases" / "v001" / "tileset.json", published, "v002")
    with pytest.raises(PublishError, match="no slashes"):
        publish_release(source / "tileset.json", published, "../escape")
    with pytest.raises(PublishError, match="must not contain"):
        publish_release(published / "active" / "tileset.json", published, "v003")


def test_verify_release_detects_tampering_missing_and_unlisted_files(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    publish_release(source / "tileset.json", published, "v001")
    release = published / "releases" / "v001"
    original = (release / "model.b3dm").read_bytes()

    (release / "model.b3dm").write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))
    with pytest.raises(PublishError, match="Checksum mismatch"):
        verify_release(published, "v001")
    (release / "model.b3dm").write_bytes(original)

    (release / "extra.txt").write_text("extra", encoding="utf-8")
    with pytest.raises(PublishError, match="unlisted files"):
        verify_release(published, "v001")
    (release / "extra.txt").unlink()

    (release / "model.b3dm").unlink()
    with pytest.raises(PublishError, match="missing files"):
        verify_release(published, "v001")
    (release / "model.b3dm").write_bytes(original)
    assert verify_release(published, "v001")["release_id"] == "v001"


def test_active_entry_is_authoritative_over_stale_metadata(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    publish_release(source / "tileset.json", published, "v001")
    publish_release(source / "tileset.json", published, "v002")

    # Simulate a crash after the tileset entry switch but before metadata/state.
    stale = {"release_id": "v001", "tileset": "tileset.json"}
    (published / "active" / "release.json").write_text(json.dumps(stale), encoding="utf-8")
    state = read_state(published)
    state["active"] = "v001"
    (published / "state.json").write_text(json.dumps(state), encoding="utf-8")

    assert active_release_id(published) == "v002"
    assert read_state(published)["active"] == "v002"


def test_rollback_previous_and_explicit_target(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    publish_release(source / "tileset.json", published, "v001")
    publish_release(source / "tileset.json", published, "v002")
    publish_release(source / "tileset.json", published, "v003")

    assert read_state(published)["previous"] == "v002"
    result = rollback_release(published)
    assert result["release_id"] == "v002"
    assert result["previous_active"] == "v003"
    assert active_release_id(published) == "v002"
    assert read_state(published)["previous"] == "v003"
    entry = json.loads((published / "active" / "tileset.json").read_text())
    assert entry["root"]["content"]["uri"] == "../releases/v002/model.b3dm"
    assert validate_tileset(published / "active" / "tileset.json", boundary=published)["valid"]

    result = rollback_release(published, target="v001")
    assert result["release_id"] == "v001"
    assert active_release_id(published) == "v001"
    assert json.loads((published / "active" / "release.json").read_text())["release_id"] == "v001"

    with pytest.raises(PublishError, match="already active"):
        rollback_release(published, target="v001")
    with pytest.raises(PublishError, match="Release not found"):
        rollback_release(published, target="v999")
    assert active_release_id(published) == "v001"
    # Releases themselves are immutable through rollback.
    assert verify_release(published, "v002")["release_id"] == "v002"
    assert verify_release(published, "v003")["release_id"] == "v003"


def test_rollback_requires_history_and_verifies_target(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    with pytest.raises(PublishError, match="No previous release"):
        rollback_release(published)
    publish_release(source / "tileset.json", published, "v001")
    with pytest.raises(PublishError, match="No previous release"):
        rollback_release(published)
    publish_release(source / "tileset.json", published, "v002")
    # Tamper with v001: rollback must verify it before touching active.
    target = published / "releases" / "v001" / "model.b3dm"
    target.write_bytes(b"tampered")
    with pytest.raises(PublishError, match="Checksum mismatch"):
        rollback_release(published)
    assert active_release_id(published) == "v002"


def test_prune_keeps_newest_active_and_previous(tmp_path):
    source = tmp_path / "source"
    published = tmp_path / "published"
    write_tileset(source)
    for number in range(1, 5):
        publish_release(source / "tileset.json", published, f"v00{number}")
    rollback_release(published, target="v002")
    assert active_release_id(published) == "v002"
    assert read_state(published)["previous"] == "v004"

    result = prune_releases(published, keep=2)

    assert set(result["kept"]) == {"v002", "v003", "v004"}
    assert result["removed"] == ["v001"]
    assert not (published / "releases" / "v001").exists()
    assert active_release_id(published) == "v002"
    assert verify_release(published, "v002")["release_id"] == "v002"
    with pytest.raises(PublishError, match=">= 1"):
        prune_releases(published, keep=0)

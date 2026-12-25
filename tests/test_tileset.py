from __future__ import annotations

import json

import pytest

from conftest import make_b3dm, make_glb, tile_document, write_tileset
from minetiles.errors import ValidationError
from minetiles.tileset import rewrite_root_tileset_uris, validate_b3dm_file, validate_tileset


def test_validate_valid_b3dm_tileset(tmp_path):
    root = tmp_path / "tiles"
    write_tileset(root, children=[{
        "boundingVolume": {"sphere": [0, 0, 0, 2]},
        "geometricError": 1,
        "content": {"uri": "child.b3dm"},
    }])
    (root / "child.b3dm").write_bytes(make_b3dm())

    report = validate_tileset(root / "tileset.json")

    assert report["valid"] is True
    assert report["asset_version"] == "1.0"
    assert report["tile_count"] == 2
    assert report["b3dm_count"] == 2
    assert report["content_references"] == 2
    assert report["max_depth"] == 1
    assert report["b3dm_bytes"] == 2 * len(make_b3dm())


def test_validate_external_tileset_and_parent_relative_uri(tmp_path):
    root = tmp_path / "tiles"
    deep = root / "subtiles" / "tiles"
    write_tileset(root, uri="subtiles/tiles/tileset.json")
    write_tileset(deep, uri="../../shared/deep.b3dm")
    shared = root / "shared"
    shared.mkdir()
    (shared / "deep.b3dm").write_bytes(make_b3dm())

    report = validate_tileset(root / "tileset.json")

    assert report["tileset_count"] == 2
    assert report["external_tileset_references"] == 1
    assert report["content_references"] == 2
    assert report["b3dm_count"] == 1


def test_validate_external_tileset_cycle(tmp_path):
    root = tmp_path / "tiles"
    root.mkdir()
    doc = tile_document("child/tileset.json")
    (root / "tileset.json").write_text(json.dumps(doc), encoding="utf-8")
    child = root / "child"
    child.mkdir()
    doc["root"]["content"]["uri"] = "../tileset.json"
    (child / "tileset.json").write_text(json.dumps(doc), encoding="utf-8")

    with pytest.raises(ValidationError, match="Cyclic"):
        validate_tileset(root / "tileset.json")


def test_glb_only_tileset_is_rejected(tmp_path):
    root = tmp_path / "tiles"
    write_tileset(root, uri="model.glb")
    (root / "model.glb").write_bytes(make_glb())

    with pytest.raises(ValidationError, match="No B3DM"):
        validate_tileset(root / "tileset.json")


@pytest.mark.parametrize(
    ("bad_bytes", "message"),
    [
        (b"b3dm", "shorter than its 28-byte header"),
        (b"xxxx" + make_b3dm()[4:], "magic"),
        (make_glb(), "Invalid B3DM magic"),
        (make_b3dm()[:12], "shorter than its 28-byte header"),
    ],
)
def test_invalid_b3dm_payloads(tmp_path, bad_bytes, message):
    root = tmp_path / "tiles"
    write_tileset(root, b3dm_bytes=bad_bytes)

    with pytest.raises(ValidationError, match=message):
        validate_tileset(root / "tileset.json")


def test_b3dm_declared_length_mismatch(tmp_path):
    path = tmp_path / "x.b3dm"
    data = bytearray(make_b3dm())
    data[8:12] = (len(data) + 4).to_bytes(4, "little")
    path.write_bytes(data)

    with pytest.raises(ValidationError, match="byteLength mismatch"):
        validate_b3dm_file(path)


def test_b3dm_invalid_embedded_glb(tmp_path):
    root = tmp_path / "tiles"
    header = bytearray(make_b3dm()[:28])
    header[8:12] = (28 + 8).to_bytes(4, "little")
    write_tileset(root, b3dm_bytes=bytes(header) + b"glTF" + b"\x00" * 4)

    with pytest.raises(ValidationError, match="GLB payload"):
        validate_tileset(root / "tileset.json")


def test_b3dm_missing_body_and_table_overflow():
    from minetiles.tileset import validate_b3dm_file

    # Header-only tile has no GLB payload.
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "empty.b3dm"
        path.write_bytes(make_b3dm()[:28])
        # declared length is adjusted to 28 to isolate the missing-payload check
        data = bytearray(path.read_bytes())
        data[8:12] = (28).to_bytes(4, "little")
        path.write_bytes(data)
        with pytest.raises(ValidationError, match="no GLB payload"):
            validate_b3dm_file(path)

        data = bytearray(make_b3dm())
        data[12:16] = (1000).to_bytes(4, "little")
        data[8:12] = (len(data)).to_bytes(4, "little")
        path.write_bytes(data)
        with pytest.raises(ValidationError, match="table lengths"):
            validate_b3dm_file(path)


def test_rejects_missing_tile_and_path_traversal(tmp_path):
    root = tmp_path / "tiles"
    outside = tmp_path / "outside.b3dm"
    outside.write_bytes(make_b3dm())
    write_tileset(root)
    (root / "model.b3dm").unlink()
    with pytest.raises(ValidationError, match="target not found"):
        validate_tileset(root / "tileset.json")

    write_tileset(root, uri="../../outside.b3dm")
    with pytest.raises(ValidationError, match="outside permitted root"):
        validate_tileset(root / "tileset.json")

    write_tileset(root, uri="%2e%2e/%2e%2e/outside.b3dm")
    with pytest.raises(ValidationError, match="outside permitted root"):
        validate_tileset(root / "tileset.json")


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda doc: doc["root"].pop("boundingVolume"), "boundingVolume"),
        (lambda doc: doc["root"]["boundingVolume"].update(box=[1, 2]), "array of 12"),
        (lambda doc: doc["root"].update(geometricError=-1), "geometricError"),
        (lambda doc: doc["root"].update(implicitTiling={"subtreeLevels": 2}), "implicitTiling"),
        (lambda doc: doc["root"].setdefault("children", []).append({
            "boundingVolume": {"region": [0, 0, 0.1, 0.1, 0, 10]},
            "geometricError": 0,
            "content": {"uri": "../escape.b3dm"},
        }), "outside permitted root"),
        (lambda doc: doc["asset"].update(version="2.0"), "asset.version"),
    ],
)
def test_rejects_malformed_tileset_documents(tmp_path, mutator, message):
    root = tmp_path / "tiles"
    write_tileset(root)
    doc = json.loads((root / "tileset.json").read_text(encoding="utf-8"))
    mutator(doc)
    (root / "tileset.json").write_text(json.dumps(doc), encoding="utf-8")

    with pytest.raises(ValidationError, match=message):
        validate_tileset(root / "tileset.json")


def test_rewrite_root_tileset_uris_recursively():
    doc = tile_document("root.b3dm")
    doc["root"]["children"] = [
        {
            "boundingVolume": {"sphere": [0, 0, 0, 1]},
            "geometricError": 0,
            "content": {"url": "legacy.b3dm"},
        },
        {
            "boundingVolume": {"sphere": [0, 0, 0, 1]},
            "geometricError": 0,
            "url": "legacy-top.b3dm",
        },
    ]

    rewritten = rewrite_root_tileset_uris(doc, "v001-test")

    assert rewritten is not doc
    assert rewritten["root"]["content"]["uri"] == "../releases/v001-test/root.b3dm"
    assert rewritten["root"]["children"][0]["content"]["url"] == "../releases/v001-test/legacy.b3dm"
    assert rewritten["root"]["children"][1]["url"] == "../releases/v001-test/legacy-top.b3dm"
    # Original document is untouched.
    assert doc["root"]["content"]["uri"] == "root.b3dm"


def test_b3dm_allows_up_to_seven_zero_alignment_padding_bytes(tmp_path):
    path = tmp_path / "padded.b3dm"
    base = make_b3dm()
    for padding in (1, 4, 7):
        data = bytearray(base + b"\x00" * padding)
        data[8:12] = len(data).to_bytes(4, "little")
        path.write_bytes(data)
        assert validate_b3dm_file(path) == len(data)

    # Standalone GLB still requires an exact byteLength match.
    glb = tmp_path / "padded.glb"
    glb.write_bytes(make_glb() + b"\x00" * 4)
    from minetiles.tileset import validate_glb_file

    with pytest.raises(ValidationError, match="byteLength mismatch"):
        validate_glb_file(glb)


def test_b3dm_rejects_excess_or_nonzero_trailing_padding(tmp_path):
    path = tmp_path / "bad-padding.b3dm"
    for padding in (b"\x00" * 8, b"\x00\x00\x01\x00"):
        data = bytearray(make_b3dm() + padding)
        data[8:12] = len(data).to_bytes(4, "little")
        path.write_bytes(data)
        with pytest.raises(ValidationError, match="byteLength mismatch"):
            validate_b3dm_file(path)

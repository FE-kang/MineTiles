from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
pytest.importorskip("pyproj")
pytest.importorskip("shapely")

from minetiles.local_tiles import ecef_transform, make_b3dm, write_b3dm_tileset
from minetiles.tileset import validate_tileset


def synthetic_surface(size: int = 41, *, cover_mask=None) -> dict:
    xs = np.arange(0.0, 22.0, 2.0)
    ys = np.arange(0.0, 22.0, 2.0)
    xx, yy = np.meshgrid(xs, ys)
    zz = (100.0 + 0.1 * xx + 0.2 * yy).astype(np.float32)
    tx = 1.0
    cols = int(round((xs[-1] - xs[0]) / tx)) + 2
    rows = int(round((ys[-1] - ys[0]) / tx)) + 2
    tex = np.zeros((rows, cols, 3), dtype=np.uint8)
    tex[..., 0] = 60
    tex[..., 1] = np.linspace(20, 220, cols, dtype=np.uint8)[None, :]
    tex[..., 2] = 150
    cov = np.ones((rows, cols), dtype=bool)
    if cover_mask is not None:
        cover_mask(cov, tex)
    return {
        "xs": xs,
        "ys": ys,
        "zz": zz,
        "tx": tx,
        "tex_ox": xs[0] - tx,
        "tex_oy": ys[0] - tx,
        "tex": tex,
        "cov": cov,
        "anchor": (46.6547, 6.5386),
    }


def test_ecef_transform_is_rigid_rotation_with_translation() -> None:
    matrix = ecef_transform(46.6547, 6.5386)
    assert len(matrix) == 16
    # Column-major: first 3 columns are orthonormal basis vectors.
    cols = [np.array(matrix[index * 4 : index * 4 + 3]) for index in range(3)]
    for index, col in enumerate(cols):
        assert math.isclose(float(np.linalg.norm(col)), 1.0, rel_tol=1e-9)
        for other in cols[index + 1 :]:
            assert abs(float(np.dot(col, other))) < 1e-9
    # Local up points outward from the ellipsoid and ECEF magnitude is Earth radius.
    ecef = np.array(matrix[12:15])
    up = cols[2]
    assert float(np.dot(ecef / np.linalg.norm(ecef), up)) > 0.99
    assert 6.3e6 < float(np.linalg.norm(ecef)) < 6.5e6


def test_make_b3dm_wraps_glb_with_aligned_length() -> None:
    glb = b"glTF" + b"\x00" * 8
    b3dm = make_b3dm(glb)
    assert b3dm[:4] == b"b3dm"
    assert len(b3dm) % 8 == 0
    total = int.from_bytes(b3dm[8:12], "little")
    assert total == len(b3dm)
    assert glb in b3dm


def test_write_b3dm_tileset_produces_valid_tiles(tmp_path: Path) -> None:
    surface = synthetic_surface()
    out = tmp_path / "odm_3dtiles"
    stats = write_b3dm_tileset(surface, out, tile_size=10.0, erosion_m=0.5)
    assert stats["tile_count"] >= 4
    tiles = sorted((out / "tiles").glob("*.b3dm"))
    assert len(tiles) == stats["tile_count"]
    assert stats["b3dm_bytes"] == sum(path.stat().st_size for path in tiles)

    document = json.loads((out / "tileset.json").read_text(encoding="utf-8"))
    root = document["root"]
    assert len(root["transform"]) == 16
    assert root["refine"] == "REPLACE"
    assert len(root["children"]) == stats["tile_count"]
    assert all(child["content"]["uri"].startswith("tiles/") for child in root["children"])

    report = validate_tileset(out / "tileset.json", boundary=out)
    assert report["valid"] is True
    assert report["tile_count"] == stats["tile_count"] + 1
    assert report["b3dm_count"] == stats["tile_count"]


def test_write_b3dm_tileset_trims_uncovered_region(tmp_path: Path) -> None:
    full = synthetic_surface()
    full_stats = write_b3dm_tileset(full, tmp_path / "full", tile_size=10.0, erosion_m=0.0)

    def cut_half(cov, _tex) -> None:
        cov[:, cov.shape[1] // 2 :] = False

    clipped = synthetic_surface(cover_mask=cut_half)
    clipped_stats = write_b3dm_tileset(
        clipped, tmp_path / "clipped", tile_size=10.0, erosion_m=0.0
    )
    assert 0 < clipped_stats["valid_cells"] < full_stats["valid_cells"]
    assert clipped_stats["tile_count"] < full_stats["tile_count"]
    report = validate_tileset(
        tmp_path / "clipped" / "tileset.json", boundary=tmp_path / "clipped"
    )
    assert report["valid"] is True


def test_write_b3dm_tileset_rejects_empty_coverage(tmp_path: Path) -> None:
    surface = synthetic_surface()

    def cover_nothing(cov, _tex) -> None:
        cov[:] = False

    empty = synthetic_surface(cover_mask=cover_nothing)
    with pytest.raises(ValueError, match="coverage became empty"):
        write_b3dm_tileset(empty, tmp_path / "empty", tile_size=10.0, erosion_m=0.5)

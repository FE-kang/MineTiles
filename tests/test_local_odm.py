from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
pytest.importorskip("pyproj")
shapely = pytest.importorskip("shapely")
from shapely.geometry import box

from minetiles import pipeline
from minetiles.local_odm import (
    EpochSurface,
    FlightInput,
    LauncherError,
    LauncherOptions,
    _interpolate_height,
    _region_geometry_enu,
    compose_surfaces,
    load_project_inputs,
    make_geo_frame,
    resolve_anchor,
)


def test_geo_frame_roundtrip() -> None:
    geo = make_geo_frame(46.654676862281384, 6.5385778407966795)
    east, north = 123.4, -56.7
    lon, lat, alt = geo.enu_to_lonlat(east, north, 540.0)
    back = geo.lonlat_to_enu(lon, lat, alt)
    assert back[0] == pytest.approx(east, abs=1e-4)
    assert back[1] == pytest.approx(north, abs=1e-4)
    assert back[2] == pytest.approx(540.0, abs=1e-4)


def test_load_project_inputs_groups_flights_and_reads_regions(tmp_path: Path) -> None:
    project = tmp_path / "mine"
    images = project / "images"
    images.mkdir(parents=True)
    for name in ("base_1.jpg", "base_2.jpg", "upd_1.jpg", "upd_2.jpg"):
        (images / name).write_bytes(b"stub")
    geometry = {
        "type": "Polygon",
        "coordinates": [[[6.53, 46.65], [6.54, 46.65], [6.54, 46.66], [6.53, 46.65]]],
    }
    (project / "minetiles" / "regions").mkdir(parents=True)
    (project / "minetiles" / "regions" / "u2.geojson").write_text(
        json.dumps(geometry), encoding="utf-8"
    )
    context = {
        "version": 1,
        "anchor": {"lat": 46.65, "lon": 6.53},
        "flights": [
            {"id": "u1", "kind": "update", "captured_at": "2020-01-01T00:00:00Z", "region": geometry},
            {"id": "base", "kind": "baseline", "captured_at": "2012-01-01T00:00:00Z"},
            {"id": "u2", "kind": "update", "captured_at": "2019-01-01T00:00:00Z"},
            {"id": "empty", "kind": "update", "captured_at": "2021-01-01T00:00:00Z", "region": geometry},
        ],
        "included": [
            {"flight_id": "base", "source": "a.jpg", "staged_name": "base_1.jpg"},
            {"flight_id": "base", "source": "b.jpg", "staged_name": "base_2.jpg"},
            {"flight_id": "u1", "source": "c.jpg", "staged_name": "upd_1.jpg"},
            {"flight_id": "u2", "source": "d.jpg", "staged_name": "upd_2.jpg"},
        ],
    }
    (project / "minetiles" / "context.json").write_text(json.dumps(context), encoding="utf-8")

    project_dir, flights, anchor = load_project_inputs(tmp_path, "mine")
    assert project_dir == project
    assert anchor == (46.65, 6.53)
    # Empty flights are skipped; baseline is ordered first, updates by capture time.
    assert [flight.id for flight in flights] == ["base", "u2", "u1"]
    assert [flight.kind for flight in flights] == ["baseline", "update", "update"]
    assert [len(flight.images) for flight in flights] == [2, 1, 1]
    assert flights[1].region_geometry == geometry  # loaded from regions/u2.geojson
    assert flights[2].region_geometry == geometry


def test_load_project_inputs_requires_baseline(tmp_path: Path) -> None:
    project = tmp_path / "mine"
    (project / "images").mkdir(parents=True)
    (project / "images" / "a.jpg").write_bytes(b"x")
    context = {
        "version": 1,
        "flights": [
            {
                "id": "u1",
                "kind": "update",
                "captured_at": "2020-01-01T00:00:00Z",
                "region": {
                    "type": "Polygon",
                    "coordinates": [[[6.53, 46.65], [6.54, 46.65], [6.54, 46.66], [6.53, 46.65]]],
                },
            }
        ],
        "included": [{"flight_id": "u1", "source": "a.jpg", "staged_name": "a.jpg"}],
    }
    (project / "minetiles").mkdir()
    (project / "minetiles" / "context.json").write_text(json.dumps(context), encoding="utf-8")
    with pytest.raises(LauncherError, match="baseline"):
        load_project_inputs(tmp_path, "mine")


def test_region_geometry_projects_polygon_and_handles_feature() -> None:
    geo = make_geo_frame(46.654676862281384, 6.5385778407966795)
    corners = [(-40.0, -20.0), (60.0, -20.0), (60.0, 30.0), (-40.0, 30.0), (-40.0, -20.0)]
    ring = []
    for east, north in corners:
        lon, lat, _ = geo.enu_to_lonlat(east, north, 0.0)
        ring.append([lon, lat])
    feature = {
        "type": "Feature",
        "geometry": {"type": "FeatureCollection", "features": [{"type": "Polygon", "coordinates": [ring]}]},
    }
    # The inner object is not a valid Feature geometry in strict GeoJSON, so use a
    # Feature wrapper around a real Polygon for the actual projection check.
    feature = {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [ring]}}
    projected = _region_geometry_enu(feature, geo)
    assert projected.is_valid
    assert projected.area == pytest.approx(100.0 * 50.0, rel=1e-4)
    assert projected.bounds == pytest.approx((-40.0, -20.0, 60.0, 30.0), abs=1e-3)
    assert projected.contains(shapely.Point(0.0, 0.0))
    assert not projected.contains(shapely.Point(80.0, 0.0))


def test_region_geometry_rejects_non_polygons() -> None:
    geo = make_geo_frame(46.654676862281384, 6.5385778407966795)
    with pytest.raises(LauncherError, match="Unsupported region GeoJSON"):
        _region_geometry_enu({"type": "Point", "coordinates": [6.53, 46.65]}, geo)


def test_resolve_anchor_prefers_configured_anchor() -> None:
    flight = FlightInput(
        id="base", kind="baseline", captured_at="", region_geometry=None, images=[]
    )
    assert resolve_anchor([flight], (46.5, 6.5)) == (46.5, 6.5)
    with pytest.raises(LauncherError, match="No anchor configured"):
        resolve_anchor([flight], None)


def test_interpolate_height_matches_bilinear_plane() -> None:
    xs = np.array([0.0, 2.0, 4.0])
    ys = np.array([10.0, 12.0, 14.0])
    grid_x, grid_y = np.meshgrid(xs, ys)
    zz = 2.0 * grid_x + 3.0 * grid_y + 5.0
    query_x = np.array([0.5, 3.2, 4.0])
    query_y = np.array([10.4, 13.1, 14.0])
    values = _interpolate_height(xs, ys, zz, query_x, query_y)
    expected = 2.0 * query_x + 3.0 * query_y + 5.0
    assert values == pytest.approx(expected, abs=1e-9)


def _mosaic_inputs(*, missing_texel: bool = False):
    xs = np.arange(-20.0, 21.0, 2.0)
    ys = np.arange(-20.0, 21.0, 2.0)
    grid_x, grid_y = np.meshgrid(xs, ys)
    baseline_zz = (100.0 + 0.1 * grid_x + 0.05 * grid_y).astype(np.float32)
    update_zz = baseline_zz + 8.0
    tx = 1.0
    ox = xs[0]
    oy = ys[0]
    ny = nx = 41
    baseline_tex = np.full((ny, nx, 3), 40, dtype=np.uint8)
    update_tex = np.full((ny, nx, 3), 200, dtype=np.uint8)
    baseline_cov = np.ones((ny, nx), dtype=bool)
    update_cov = np.ones((ny, nx), dtype=bool)
    if missing_texel:
        update_cov[20, 20] = False
    region = box(-16.5, -16.5, 16.5, 16.5)
    baseline = EpochSurface(
        "base", "baseline", xs, ys, baseline_zz, tx, ox, oy,
        baseline_tex, baseline_cov, None, None,
    )
    update = EpochSurface(
        "upd", "update", xs, ys, update_zz, tx, ox, oy,
        update_tex, update_cov, None, region,
    )
    return baseline, update, region


def test_compose_surfaces_blends_height_and_colour_at_region_boundary() -> None:
    baseline, update, region = _mosaic_inputs()
    options = LauncherOptions(blend_height=6.0, blend_color=10.0)
    surface, metrics = compose_surfaces(baseline, [update], options)

    xs, ys = baseline.xs, baseline.ys
    ix = int(np.where(xs == 0.0)[0][0])
    iy = int(np.where(ys == 0.0)[0][0])
    # Deep interior takes the newer height and colour completely.
    assert surface["zz"][iy, ix] == pytest.approx(float(update.zz[iy, ix]), abs=1e-3)
    # Outside the region stays exactly on the baseline surface.
    assert surface["zz"][0, 0] == pytest.approx(float(baseline.zz[0, 0]), abs=1e-6)
    assert surface["zz"][-1, -1] == pytest.approx(float(baseline.zz[-1, -1]), abs=1e-6)
    # No cell-to-cell cliff: the 8 m change is feathered over 6 m.
    max_step = float(np.abs(np.diff(surface["zz"], axis=1)).max())
    baseline_step = float(np.abs(np.diff(baseline.zz, axis=1)).max())
    assert max_step < 4.5
    assert max_step > baseline_step
    # Interior texel fully replaced; texel just inside the boundary is mostly baseline.
    center = surface["tex"][20, 20]
    assert center.tolist() == [200, 200, 200]
    # Coverage is complete and the seam colour step is far below the raw mismatch.
    report = metrics["updates"][0]
    assert report["coverage"]["region_coverage"] == 1.0
    assert report["coverage"]["boundary_band_coverage"] == 1.0
    assert report["coverage"]["outer_band_coverage"] == 1.0
    assert report["height_delta_m"]["interior_median"] == pytest.approx(8.0, abs=0.1)
    assert report["color"]["raw_boundary_delta"] > 100
    assert report["color"]["seam_delta"] < 10
    assert report["boundary_height"]["merged_max_step_m"] < report["boundary_height"].get(
        "raw_mismatch_p95_m", 100.0
    )
    assert metrics["merged_coverage_texels"] == metrics["baseline_coverage_texels"]


def test_compose_surfaces_rejects_update_holes() -> None:
    baseline, update, _region = _mosaic_inputs(missing_texel=True)
    options = LauncherOptions(blend_height=6.0, blend_color=10.0, coverage_threshold=0.9999)
    with pytest.raises(LauncherError, match="coverage"):
        compose_surfaces(baseline, [update], options)


def test_compose_surfaces_rejects_region_without_grid_nodes() -> None:
    baseline, update, _region = _mosaic_inputs()
    update.region = box(500.0, 500.0, 510.0, 510.0)
    with pytest.raises(LauncherError, match="region contains no height grid nodes"):
        compose_surfaces(baseline, [update], LauncherOptions(blend_height=6.0, blend_color=20.0))


def test_write_local_context_carries_flights_regions_and_anchor(tmp_path: Path) -> None:
    project = tmp_path / "datasets" / "mine"
    effective = {
        "included": [
            {"flight_id": "baseline-2012", "source": "IMG_1.JPG", "staged_name": "baseline-2012__IMG_1.JPG"},
            {"flight_id": "update-2019", "source": "ER_1.JPG", "staged_name": "update-2019__ER_1.JPG"},
        ]
    }
    geometry = {
        "type": "Polygon",
        "coordinates": [[[6.53, 46.65], [6.54, 46.65], [6.54, 46.66], [6.53, 46.65]]],
    }
    source = {
        "kind": "catalog-effective-images",
        "flights": [
            {"id": "baseline-2012", "kind": "baseline", "captured_at": "2012-05-30T08:15:00Z"},
            {
                "id": "update-2019",
                "kind": "update",
                "captured_at": "2019-02-21T12:44:00Z",
                "region_geometry": geometry,
            },
        ],
    }
    path = pipeline._write_local_context(
        project, source, effective, {"lat": 46.65, "lon": 6.53}
    )
    assert path == project / "minetiles" / "context.json"
    context = json.loads(path.read_text(encoding="utf-8"))
    assert context["version"] == 1
    assert context["anchor"] == {"lat": 46.65, "lon": 6.53}
    assert [flight["id"] for flight in context["flights"]] == ["baseline-2012", "update-2019"]
    assert context["flights"][1]["region"] == geometry
    assert context["included"][1]["staged_name"] == "update-2019__ER_1.JPG"
    region_file = project / "minetiles" / "regions" / "update-2019.geojson"
    assert json.loads(region_file.read_text(encoding="utf-8")) == geometry


def test_local_catalog_anchor_is_independent_of_update_flight(tmp_path: Path) -> None:
    from minetiles.config import load_settings

    config = tmp_path / "minetiles.toml"
    config.write_text(
        '''[paths]
imagery = "imagery"
work = "work"
runs = "runs"
published = "published"

[odm]
mode = "local"
local_executable = "minetiles-local-odm"
project_name = "mine"

[lock]
timeout_seconds = 0
''',
        encoding="utf-8",
    )
    settings = load_settings(config)
    anchor_a = pipeline._catalog_anchor(
        settings,
        [{"id": "baseline", "kind": "baseline"}],
    )
    anchor_b = pipeline._catalog_anchor(
        settings,
        [
            {"id": "baseline", "kind": "baseline"},
            {"id": "update", "kind": "update"},
        ],
    )
    assert anchor_a is None
    assert anchor_b is None

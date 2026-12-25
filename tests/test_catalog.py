from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from PIL import Image, ExifTags

from minetiles import catalog
from minetiles.errors import CatalogError, ValidationError


def make_flight_dir(root: Path, positions: dict[str, tuple[float, float]] | None = None,
                    make_files: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if make_files:
        for name in (positions or {}):
            image = root / name
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(f"raw-{name}".encode())
    if positions is not None:
        lines = ["filename,latitude,longitude"]
        for name, (lat, lon) in positions.items():
            lines.append(f"{name},{lat},{lon}")
        (root / "positions.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def polygon_file(path: Path, min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> Path:
    path.write_text(json.dumps({
        "type": "Polygon",
        "coordinates": [[
            [min_lon, min_lat], [max_lon, min_lat], [max_lon, max_lat],
            [min_lon, max_lat], [min_lon, min_lat],
        ]],
    }), encoding="utf-8")
    return path


def test_region_geojson_with_feature_collection_hole_and_boundary(tmp_path):
    data = {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature",
            "properties": {},
            "geometry": {
                "type": "MultiPolygon",
                "coordinates": [
                    [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]],
                     [[3, 3], [7, 3], [7, 7], [3, 7], [3, 3]]],
                    [[[20, 20], [21, 20], [21, 21], [20, 21], [20, 20]]],
                ],
            },
        }],
    }
    path = tmp_path / "region.geojson"
    path.write_text(json.dumps(data), encoding="utf-8")
    region = catalog.Region.from_geojson(path)

    assert region.contains(catalog.Position(1, 1)) is True
    assert region.contains(catalog.Position(5, 5)) is False
    assert region.contains(catalog.Position(3, 5)) is False  # hole boundary excluded
    assert region.contains(catalog.Position(0, 5)) is True  # outer boundary included
    assert region.contains(catalog.Position(20.5, 20.5)) is True
    assert region.contains(catalog.Position(15, 5)) is False
    assert region.to_geojson()["type"] == "MultiPolygon"

    data["features"][0]["geometry"]["coordinates"][0][0][-1] = [0, 1]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="closed"):
        catalog.Region.from_geojson(path)


def test_add_flight_archives_all_raw_data_and_retains_source(tmp_path):
    imagery = tmp_path / "imagery"
    source = make_flight_dir(tmp_path / "source", {
        "north/a.jpg": (31.0, 121.0),
        "b.png": (31.1, 121.1),
    })
    flight = catalog.add_flight(
        imagery, source, flight_id="baseline-01", kind="baseline",
        captured_at="2026-01-01T00:00:00Z",
    )

    assert flight.photo_count == 2
    assert (imagery / "flights" / "baseline-01" / "photos" / "north" / "a.jpg").read_bytes() == b"raw-north/a.jpg"
    assert (imagery / "flights" / "baseline-01" / "photos" / "b.png").read_bytes() == b"raw-b.png"
    assert (imagery / "flights" / "baseline-01" / "positions.csv").is_file()
    assert (source / "north" / "a.jpg").is_file()  # source is copied, never moved
    assert (source / "positions.csv").is_file()
    assert catalog.list_flights(imagery)[0].id == "baseline-01"

    with pytest.raises(CatalogError, match="already exists"):
        catalog.add_flight(imagery, source, flight_id="baseline-01", kind="baseline",
                           captured_at="2026-01-02T00:00:00Z")
    with pytest.raises(CatalogError, match="baseline flight already exists"):
        catalog.add_flight(imagery, source, flight_id="baseline-02", kind="baseline",
                           captured_at="2026-01-02T00:00:00Z")


def test_update_rules_region_and_timestamp(tmp_path):
    imagery = tmp_path / "imagery"
    source = make_flight_dir(tmp_path / "source", {"a.jpg": (5.0, 5.0)})
    catalog.add_flight(imagery, source, flight_id="base", kind="baseline",
                       captured_at="2026-02-01T00:00:00Z")
    region = polygon_file(tmp_path / "region.geojson", 0, 0, 10, 10)

    with pytest.raises(ValidationError, match="requires --region"):
        catalog.add_flight(imagery, source, flight_id="u1", kind="update",
                           captured_at="2026-02-02T00:00:00Z")
    with pytest.raises(CatalogError, match="later than the latest"):
        catalog.add_flight(imagery, source, flight_id="u1", kind="update",
                           captured_at="2026-01-01T00:00:00Z", region_file=region)
    bad_region = polygon_file(tmp_path / "bad-region.geojson", 20, 20, 30, 30)
    catalog.add_flight(imagery, source, flight_id="u1", kind="update",
                       captured_at="2026-02-02T00:00:00Z", region_file=bad_region)
    assert (imagery / "flights" / "u1" / "region.geojson").is_file()
    with pytest.raises(CatalogError, match="outside its update region"):
        catalog.select_effective_images(imagery)

    with pytest.raises(CatalogError, match="later than the latest"):
        catalog.add_flight(imagery, source, flight_id="u2", kind="update",
                           captured_at="2026-02-02T00:00:00Z", region_file=region)


def test_effective_selection_uses_latest_overlapping_update_and_keeps_archive(tmp_path):
    imagery = tmp_path / "imagery"
    base_source = make_flight_dir(tmp_path / "base", {
        "inside.jpg": (31.15, 121.15),   # in upd1 only
        "both.jpg": (31.1, 121.1),       # in upd1 and upd2
        "outside.jpg": (32.0, 122.0),    # in no update
    })
    catalog.add_flight(imagery, base_source, flight_id="baseline", kind="baseline",
                       captured_at="2026-01-01T00:00:00Z")

    region1 = polygon_file(tmp_path / "r1.geojson", 121.0, 31.0, 121.2, 31.2)
    upd1_source = make_flight_dir(tmp_path / "upd1", {
        "new.jpg": (31.02, 121.02),      # inside its region, in upd2 too
        "near.jpg": (31.18, 121.18),     # in upd1 only
    })
    catalog.add_flight(imagery, upd1_source, flight_id="update-1", kind="update",
                       captured_at="2026-02-01T00:00:00Z", region_file=region1)

    region2 = polygon_file(tmp_path / "r2.geojson", 121.01, 31.0, 121.12, 31.12)
    upd2_source = make_flight_dir(tmp_path / "upd2", {"latest.jpg": (31.03, 121.03)})
    catalog.add_flight(imagery, upd2_source, flight_id="update-2", kind="update",
                       captured_at="2026-03-01T00:00:00Z", region_file=region2)

    included, excluded = catalog.select_effective_images(imagery)
    included_names = {(item.flight.id, item.relative_path) for item in included}
    excluded_names = {(item.flight.id, item.relative_path, item.superseded_by) for item in excluded}

    assert included_names == {
        ("baseline", "outside.jpg"),
        ("update-1", "near.jpg"),
        ("update-2", "latest.jpg"),
    }
    assert excluded_names == {
        ("baseline", "inside.jpg", "update-1"),
        ("baseline", "both.jpg", "update-2"),
        ("update-1", "new.jpg", "update-2"),
    }
    # All raw flights are retained regardless of selection.
    for flight, name in (("baseline", "inside.jpg"), ("update-1", "near.jpg"), ("update-2", "latest.jpg")):
        assert (imagery / "flights" / flight / "photos" / name).is_file()

    staging = tmp_path / "staging"
    manifest_path = tmp_path / "effective-images.json"
    manifest = catalog.materialize_effective_images(imagery, staging, manifest_path)
    assert manifest["included_count"] == 3
    assert manifest["excluded_count"] == 3
    assert sorted(path.name for path in staging.iterdir()) == [
        "baseline__outside.jpg", "update-1__near.jpg", "update-2__latest.jpg",
    ]
    # Staging is a disposable copy, not a hard link into the raw archive.
    archive_file = imagery / "flights" / "update-2" / "photos" / "latest.jpg"
    staged_file = staging / "update-2__latest.jpg"
    assert archive_file.stat().st_ino != staged_file.stat().st_ino
    assert staged_file.read_bytes() == archive_file.read_bytes()

    # Refusing a non-empty staging directory prevents accidental image mixing.
    with pytest.raises(CatalogError, match="not empty"):
        catalog.materialize_effective_images(imagery, staging, manifest_path)


def test_effective_selection_requires_gps_when_updates_exist(tmp_path):
    imagery = tmp_path / "imagery"
    source = make_flight_dir(tmp_path / "base", None)
    (source / "a.jpg").write_bytes(b"no-exif")
    catalog.add_flight(imagery, source, flight_id="base", kind="baseline",
                       captured_at="2026-01-01T00:00:00Z")
    upd = make_flight_dir(tmp_path / "upd", {"b.jpg": (5.0, 5.0)})
    region = polygon_file(tmp_path / "r.geojson", 0, 0, 10, 10)
    catalog.add_flight(imagery, upd, flight_id="u1", kind="update",
                       captured_at="2026-02-01T00:00:00Z", region_file=region)

    with pytest.raises(CatalogError, match="missing GPS"):
        catalog.select_effective_images(imagery)


def write_gps_jpeg(path: Path, lat: tuple[float, float, float], lon: tuple[float, float, float],
                   lat_ref: str = "N", lon_ref: str = "E") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (4, 4), "red")
    exif = Image.Exif()
    exif[ExifTags.IFD.GPSInfo] = {1: lat_ref, 2: lat, 3: lon_ref, 4: lon}
    image.save(path, exif=exif)


def test_exif_gps_reading_and_southern_western_hemispheres(tmp_path):
    path = tmp_path / "gps.jpg"
    write_gps_jpeg(path, (31, 30, 0), (121, 15, 0), "S", "W")
    position = catalog.read_exif_gps(path)
    assert position is not None
    assert position.lat == pytest.approx(-31.5)
    assert position.lon == pytest.approx(-121.25)

    not_image = tmp_path / "not.jpg"
    not_image.write_bytes(b"plain")
    assert catalog.read_exif_gps(not_image) is None


def test_update_flight_can_use_exif_gps_instead_of_positions_csv(tmp_path):
    imagery = tmp_path / "imagery"
    source = tmp_path / "source"
    write_gps_jpeg(source / "base-inside.jpg", (31, 3, 0), (121, 3, 0))
    write_gps_jpeg(source / "base-outside.jpg", (32, 0, 0), (122, 0, 0))
    catalog.add_flight(imagery, source, flight_id="base", kind="baseline",
                       captured_at="2026-01-01T00:00:00Z")
    update = tmp_path / "update"
    write_gps_jpeg(update / "new.jpg", (31, 5, 0), (121, 5, 0))
    region = polygon_file(tmp_path / "r.geojson", 121.0, 31.0, 121.2, 31.2)
    catalog.add_flight(imagery, update, flight_id="upd", kind="update",
                       captured_at="2026-02-01T00:00:00Z", region_file=region)

    included, excluded = catalog.select_effective_images(imagery)
    assert {(item.flight.id, item.relative_path) for item in included} == {
        ("base", "base-outside.jpg"), ("upd", "new.jpg")
    }
    assert [(item.flight.id, item.relative_path) for item in excluded] == [
        ("base", "base-inside.jpg")
    ]


def test_positions_csv_rejects_bad_headers_and_coordinates(tmp_path):
    path = tmp_path / "positions.csv"
    path.write_text("name,lat,lon\na.jpg,1,2\n", encoding="utf-8")
    with pytest.raises(CatalogError, match="filename,latitude,longitude"):
        catalog._read_positions_csv(path)
    path.write_text("filename,latitude,longitude\na.jpg,91,2\n", encoding="utf-8")
    with pytest.raises(CatalogError, match="Out-of-range"):
        catalog._read_positions_csv(path)

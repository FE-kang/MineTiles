"""Flight archive, update regions, and effective imagery selection.

The archive keeps every flight. For a full-mine reconstruction, a later update
region supersedes images from older flights whose camera positions fall inside
that region. This prevents stale and new observations of the same ground from
being mixed into one reconstruction.
"""

from __future__ import annotations

import csv
import json
import math
import os
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import CatalogError, ValidationError
from .fsutil import read_json, utc_now_iso, write_json_atomic

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dng"}
FLIGHT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

Point = tuple[float, float]  # (longitude, latitude)
Ring = tuple[Point, ...]
Polygon = tuple[Ring, ...]  # outer ring followed by optional holes


@dataclass(frozen=True)
class Position:
    lon: float
    lat: float


@dataclass(frozen=True)
class Flight:
    id: str
    kind: str
    captured_at: str
    added_at: str
    photo_count: int
    region: str | None
    positions: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "captured_at": self.captured_at,
            "added_at": self.added_at,
            "photo_count": self.photo_count,
            "region": self.region,
            "positions": self.positions,
        }


def _normalize_timestamp(value: str | None) -> str:
    if value is None or value == "":
        return utc_now_iso()
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"Invalid captured-at timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _catalog_path(imagery_dir: Path) -> Path:
    return Path(imagery_dir) / "catalog.json"


def flight_dir(imagery_dir: Path, flight_id: str) -> Path:
    return Path(imagery_dir) / "flights" / flight_id


def flight_photos_dir(imagery_dir: Path, flight_id: str) -> Path:
    return flight_dir(imagery_dir, flight_id) / "photos"


def _load_catalog(imagery_dir: Path) -> dict[str, Any]:
    path = _catalog_path(imagery_dir)
    if not path.is_file():
        return {"version": 1, "flights": []}
    try:
        data = read_json(path)
    except (OSError, ValueError) as exc:
        raise CatalogError(f"Cannot read flight catalog {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("flights"), list):
        raise CatalogError(f"Unsupported flight catalog format: {path}")
    return data


def _flights_from_catalog(data: dict[str, Any]) -> list[Flight]:
    flights: list[Flight] = []
    for raw in data["flights"]:
        try:
            flights.append(
                Flight(
                    id=str(raw["id"]),
                    kind=str(raw["kind"]),
                    captured_at=str(raw["captured_at"]),
                    added_at=str(raw["added_at"]),
                    photo_count=int(raw["photo_count"]),
                    region=raw.get("region"),
                    positions=raw.get("positions"),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CatalogError("Malformed entry in flight catalog") from exc
    return flights


def list_flights(imagery_dir: Path) -> list[Flight]:
    flights = _flights_from_catalog(_load_catalog(imagery_dir))
    return sorted(flights, key=lambda item: (item.captured_at, item.id))


def _list_image_files(root: Path) -> list[Path]:
    if not root.is_dir():
        raise CatalogError(f"Images directory not found: {root}")
    files = []
    for path in root.rglob("*"):
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            files.append(path)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def list_images(root: Path) -> list[Path]:
    return _list_image_files(Path(root))


def add_flight(
    imagery_dir: Path,
    source_images: Path,
    *,
    flight_id: str,
    kind: str,
    captured_at: str | None = None,
    region_file: Path | None = None,
) -> Flight:
    """Copy a flight into the permanent archive and register it in the catalog."""
    imagery_dir = Path(imagery_dir)
    source_images = Path(source_images)
    if not FLIGHT_ID_RE.fullmatch(flight_id):
        raise ValidationError("flight id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    if kind not in {"baseline", "update"}:
        raise ValidationError("kind must be 'baseline' or 'update'")
    if kind == "update" and region_file is None:
        raise ValidationError("An update flight requires --region with a GeoJSON polygon")
    if kind == "baseline" and region_file is not None:
        raise ValidationError("A baseline flight must cover the whole mine and takes no --region")

    catalog = _load_catalog(imagery_dir)
    flights = _flights_from_catalog(catalog)
    if any(item.id == flight_id for item in flights):
        raise CatalogError(f"Flight already exists: {flight_id}")
    baseline = next((item for item in flights if item.kind == "baseline"), None)
    if kind == "baseline" and baseline is not None:
        raise CatalogError(f"A baseline flight already exists: {baseline.id}")
    if kind == "update" and baseline is None:
        raise CatalogError("Add the baseline flight before adding update flights")

    capture = _normalize_timestamp(captured_at)
    if kind == "update":
        latest_capture = max(item.captured_at for item in flights)
        if capture <= latest_capture:
            raise CatalogError(
                f"Update captured_at ({capture}) must be later than the latest archived "
                f"flight ({latest_capture})"
            )

    region: Region | None = None
    if region_file is not None:
        region = Region.from_geojson(Path(region_file))

    files = _list_image_files(source_images)
    if not files:
        raise CatalogError(f"No supported images found in {source_images}")
    source_positions = source_images / "positions.csv"
    if source_positions.exists() and not source_positions.is_file():
        raise CatalogError(f"positions.csv is not a regular file: {source_positions}")

    flights_root = imagery_dir / "flights"
    flights_root.mkdir(parents=True, exist_ok=True)
    destination = flight_dir(imagery_dir, flight_id)
    if destination.exists():
        raise CatalogError(f"Flight directory already exists: {destination}")
    temp = flights_root / f".tmp-{flight_id}-{secrets.token_hex(4)}"
    temp.mkdir()
    try:
        photos = temp / "photos"
        for path in files:
            relative = path.relative_to(source_images)
            target = photos / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        positions_name: str | None = None
        if source_positions.is_file():
            shutil.copy2(source_positions, temp / "positions.csv")
            positions_name = "positions.csv"
        if region is not None:
            region_text = json.dumps(region.to_geojson(), ensure_ascii=False, indent=2) + "\n"
            (temp / "region.geojson").write_text(region_text, encoding="utf-8")
        os.replace(temp, destination)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    flight = Flight(
        id=flight_id,
        kind=kind,
        captured_at=capture,
        added_at=utc_now_iso(),
        photo_count=len(files),
        region="region.geojson" if region is not None else None,
        positions=positions_name,
    )
    catalog["flights"].append(flight.to_dict())
    try:
        write_json_atomic(_catalog_path(imagery_dir), catalog)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return flight


def _ring_boundary(point: Point, ring: Ring, epsilon: float = 1e-12) -> bool:
    x, y = point
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        cross = (x - x1) * (y2 - y1) - (y - y1) * (x2 - x1)
        if abs(cross) <= epsilon * max(1.0, abs(x2 - x1), abs(y2 - y1)):
            if min(x1, x2) - epsilon <= x <= max(x1, x2) + epsilon and min(y1, y2) - epsilon <= y <= max(y1, y2) + epsilon:
                return True
    return False


def _ring_contains(point: Point, ring: Ring) -> bool:
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y):
            x_intersection = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < x_intersection:
                inside = not inside
    return inside


@dataclass(frozen=True)
class Region:
    """A WGS84 lon/lat update region made of polygons with optional holes."""

    polygons: tuple[Polygon, ...]

    @classmethod
    def from_geojson(cls, path: Path) -> "Region":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Cannot read region GeoJSON {path}: {exc}") from exc

        polygons_raw: list[Any] = []

        def collect(obj: Any) -> None:
            if not isinstance(obj, dict):
                raise ValidationError("GeoJSON object must be a mapping")
            obj_type = obj.get("type")
            if obj_type == "FeatureCollection":
                features = obj.get("features")
                if not isinstance(features, list) or not features:
                    raise ValidationError("Region FeatureCollection has no features")
                for feature in features:
                    collect(feature)
            elif obj_type == "Feature":
                collect(obj.get("geometry"))
            elif obj_type == "Polygon":
                polygons_raw.append(obj.get("coordinates"))
            elif obj_type == "MultiPolygon":
                coords = obj.get("coordinates")
                if not isinstance(coords, list):
                    raise ValidationError("MultiPolygon coordinates must be an array")
                polygons_raw.extend(coords)
            else:
                raise ValidationError("Region must be GeoJSON Polygon, MultiPolygon, or Feature containing one")

        collect(data)
        if not polygons_raw:
            raise ValidationError("Region contains no polygon")

        polygons: list[Polygon] = []
        for raw_polygon in polygons_raw:
            if not isinstance(raw_polygon, list) or not raw_polygon:
                raise ValidationError("Polygon must contain an outer ring")
            rings: list[Ring] = []
            for raw_ring in raw_polygon:
                if not isinstance(raw_ring, list) or len(raw_ring) < 4:
                    raise ValidationError("Polygon rings need at least four positions")
                ring: list[Point] = []
                for raw_point in raw_ring:
                    if not isinstance(raw_point, (list, tuple)) or len(raw_point) < 2:
                        raise ValidationError("Ring positions need longitude and latitude")
                    lon, lat = raw_point[0], raw_point[1]
                    if isinstance(lon, bool) or isinstance(lat, bool):
                        raise ValidationError("Ring coordinates must be numbers")
                    try:
                        lon_f, lat_f = float(lon), float(lat)
                    except (TypeError, ValueError) as exc:
                        raise ValidationError("Ring coordinates must be numbers") from exc
                    if not (math.isfinite(lon_f) and math.isfinite(lat_f)):
                        raise ValidationError("Ring coordinates must be finite")
                    if not (-180 <= lon_f <= 180 and -90 <= lat_f <= 90):
                        raise ValidationError("Region coordinates must be WGS84 longitude/latitude")
                    ring.append((lon_f, lat_f))
                if ring[0] != ring[-1]:
                    raise ValidationError("GeoJSON polygon rings must be closed")
                rings.append(tuple(ring))
            polygons.append(tuple(rings))
        return cls(tuple(polygons))

    def contains(self, position: Position) -> bool:
        point: Point = (position.lon, position.lat)
        for polygon in self.polygons:
            outer = polygon[0]
            if _ring_boundary(point, outer):
                return True
            if not _ring_contains(point, outer):
                continue
            excluded = False
            for hole in polygon[1:]:
                if _ring_boundary(point, hole) or _ring_contains(point, hole):
                    excluded = True
                    break
            if not excluded:
                return True
        return False

    def to_geojson(self) -> dict[str, Any]:
        def ring_list(ring: Ring) -> list[list[float]]:
            return [[lon, lat] for lon, lat in ring]

        polygons = [[ring_list(ring) for ring in polygon] for polygon in self.polygons]
        if len(polygons) == 1:
            return {"type": "Polygon", "coordinates": polygons[0]}
        return {"type": "MultiPolygon", "coordinates": polygons}


def _parse_dms(value: Any) -> float:
    if isinstance(value, (tuple, list)):
        degrees, minutes, seconds = (float(item) for item in value)
    else:
        degrees, minutes, seconds = float(value), 0.0, 0.0
    return degrees + minutes / 60.0 + seconds / 3600.0


def read_exif_gps(path: Path) -> Position | None:
    """Read GPS from JPEG/TIFF-style EXIF. Returns None when unavailable."""
    try:
        from PIL import ExifTags, Image
    except ImportError:
        return None
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
        if not gps or 2 not in gps or 4 not in gps:
            return None
        lat = _parse_dms(gps[2])
        lon = _parse_dms(gps[4])
        lat_ref = gps.get(1, "N")
        lon_ref = gps.get(3, "E")
        if isinstance(lat_ref, bytes):
            lat_ref = lat_ref.decode("ascii", "ignore")
        if isinstance(lon_ref, bytes):
            lon_ref = lon_ref.decode("ascii", "ignore")
        if str(lat_ref).strip().upper().startswith("S"):
            lat = -lat
        if str(lon_ref).strip().upper().startswith("W"):
            lon = -lon
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return Position(lon, lat)
    except Exception:
        return None


def _read_positions_csv(path: Path) -> tuple[dict[str, Position], dict[str, list[Position]]]:
    exact: dict[str, Position] = {}
    by_basename: dict[str, list[Position]] = {}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise CatalogError(f"positions.csv has no header: {path}")
            normalized = {name.strip().lower(): name for name in reader.fieldnames}
            name_col = normalized.get("filename") or normalized.get("file")
            lat_col = normalized.get("latitude") or normalized.get("lat")
            lon_col = normalized.get("longitude") or normalized.get("lon") or normalized.get("long")
            if not name_col or not lat_col or not lon_col:
                raise CatalogError(
                    f"positions.csv needs filename,latitude,longitude columns: {path}"
                )
            for row in reader:
                filename = (row.get(name_col) or "").strip()
                if not filename:
                    continue
                try:
                    lat = float((row.get(lat_col) or "").strip())
                    lon = float((row.get(lon_col) or "").strip())
                except ValueError as exc:
                    raise CatalogError(f"Invalid position for {filename!r} in {path}") from exc
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise CatalogError(f"Out-of-range position for {filename!r} in {path}")
                pos = Position(lon, lat)
                key = filename.replace("\\", "/")
                exact[key] = pos
                by_basename.setdefault(Path(key).name, []).append(pos)
    except OSError as exc:
        raise CatalogError(f"Cannot read {path}: {exc}") from exc
    return exact, by_basename


def _positions_for_flight(imagery_dir: Path, flight: Flight, files: list[Path]) -> dict[str, Position]:
    base = flight_dir(imagery_dir, flight.id)
    photos = base / "photos"
    exact: dict[str, Position] = {}
    by_basename: dict[str, list[Position]] = {}
    if flight.positions:
        exact, by_basename = _read_positions_csv(base / flight.positions)

    result: dict[str, Position] = {}
    missing: list[str] = []
    for file_path in files:
        relative = file_path.relative_to(photos).as_posix()
        pos = exact.get(relative)
        if pos is None:
            candidates = by_basename.get(file_path.name, [])
            if len(candidates) == 1:
                pos = candidates[0]
        if pos is None:
            pos = read_exif_gps(file_path)
        if pos is None:
            missing.append(relative)
        else:
            result[relative] = pos
    if missing:
        example = ", ".join(missing[:5])
        raise CatalogError(
            f"Flight {flight.id}: missing GPS for {len(missing)} image(s): {example}. "
            "Provide EXIF GPS or positions.csv (filename,latitude,longitude)."
        )
    return result


@dataclass(frozen=True)
class PlannedImage:
    flight: Flight
    relative_path: str
    position: Position | None
    superseded_by: str | None = None


def flight_positions(imagery_dir: Path, flight: Flight) -> dict[str, Position]:
    """Return camera positions for every image in an archived flight."""
    photos = flight_photos_dir(imagery_dir, flight.id)
    return _positions_for_flight(imagery_dir, flight, _list_image_files(photos))


def select_effective_images(imagery_dir: Path) -> tuple[list[PlannedImage], list[PlannedImage]]:
    """Return (included, excluded) images for a full-mine reconstruction.

    With no update flights every baseline image is included. Once updates exist,
    every image needs a camera position. Update images must lie inside their own
    declared region. Each image is superseded by the latest later update whose
    region contains its camera position.
    """
    imagery_dir = Path(imagery_dir)
    flights = list_flights(imagery_dir)
    baseline = next((item for item in flights if item.kind == "baseline"), None)
    if baseline is None:
        raise CatalogError("No baseline flight in catalog; add a baseline first")
    updates = [item for item in flights if item.kind == "update"]
    photos_by_flight = {
        flight.id: _list_image_files(flight_photos_dir(imagery_dir, flight.id))
        for flight in flights
    }

    if not updates:
        included = [
            PlannedImage(flight=baseline, relative_path=path.relative_to(flight_photos_dir(imagery_dir, baseline.id)).as_posix(), position=None)
            for path in photos_by_flight[baseline.id]
        ]
        return included, []

    regions = {
        flight.id: Region.from_geojson(flight_dir(imagery_dir, flight.id) / "region.geojson")
        for flight in updates
    }
    positions: dict[str, dict[str, Position]] = {}
    for flight in flights:
        positions[flight.id] = _positions_for_flight(
            imagery_dir, flight, photos_by_flight[flight.id]
        )

    included: list[PlannedImage] = []
    excluded: list[PlannedImage] = []
    for index, flight in enumerate(flights):
        later_updates = [
            later for later in flights[index + 1 :] if later.kind == "update"
        ]
        for path in photos_by_flight[flight.id]:
            relative = path.relative_to(flight_photos_dir(imagery_dir, flight.id)).as_posix()
            pos = positions[flight.id][relative]
            if flight.kind == "update" and not regions[flight.id].contains(pos):
                raise CatalogError(
                    f"Flight {flight.id}: image {relative} lies outside its update region. "
                    "Expand the GeoJSON region to cover every photo in the update flight."
                )
            superseded_by = next(
                (later.id for later in reversed(later_updates) if regions[later.id].contains(pos)),
                None,
            )
            image = PlannedImage(
                flight=flight,
                relative_path=relative,
                position=pos,
                superseded_by=superseded_by,
            )
            if superseded_by is None:
                included.append(image)
            else:
                excluded.append(image)
    if not included:
        raise CatalogError("Effective imagery set is empty after applying updates")
    return included, excluded


def materialize_effective_images(
    imagery_dir: Path,
    destination_images: Path,
    manifest_path: Path,
) -> dict[str, Any]:
    """Create a flat image directory for ODM and write an effective-set manifest."""
    destination_images = Path(destination_images)
    manifest_path = Path(manifest_path)
    if destination_images.exists() and any(destination_images.iterdir()):
        raise CatalogError(f"Destination image directory is not empty: {destination_images}")
    included, excluded = select_effective_images(imagery_dir)
    destination_images.mkdir(parents=True, exist_ok=True)

    used_names: set[str] = set()
    included_records: list[dict[str, Any]] = []
    for image in included:
        flat = f"{image.flight.id}__{image.relative_path.replace('/', '__')}"
        name = flat
        suffix = 1
        while name in used_names:
            suffix += 1
            name = f"{flat}__{suffix}"
        used_names.add(name)
        source = flight_photos_dir(imagery_dir, image.flight.id) / image.relative_path
        # Copy rather than hard-link: ODM receives a disposable working copy, so
        # the archived raw flight can never be modified through the staging area.
        shutil.copy2(source, destination_images / name)
        included_records.append(
            {
                "flight_id": image.flight.id,
                "source": image.relative_path,
                "staged_name": name,
                "lon": image.position.lon if image.position else None,
                "lat": image.position.lat if image.position else None,
            }
        )
    manifest = {
        "version": 1,
        "generated_at": utc_now_iso(),
        "included_count": len(included_records),
        "excluded_count": len(excluded),
        "included": included_records,
        "excluded": [
            {
                "flight_id": image.flight.id,
                "source": image.relative_path,
                "superseded_by": image.superseded_by,
            }
            for image in excluded
        ],
    }
    write_json_atomic(manifest_path, manifest)
    return manifest

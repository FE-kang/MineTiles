"""Docker-free, ODM-compatible local reconstruction launcher.

OpenDroneMap normally reconstructs imagery in Docker and exports 3D Tiles via
Obj2Tiles. This module provides a CPU-only local launcher for the same staging
contract so MineTiles can rebuild and publish complete B3DM tilesets in
environments without Docker, CUDA, or GPU PatchMatch dense stereo.

Pipeline summary:

1. Group staged images by catalog flight (baseline versus update regions).
2. Run CPU pycolmap incremental SfM per flight and georeference each sparse
   model to a shared WGS84/ENU frame using EXIF GPS.
3. Build a continuous 2.5D terrain height grid per flight from the filtered
   sparse cloud and project full-resolution source photos onto the grid.
4. Overlay update flights inside their regions with feathered height and colour
   blending at region boundaries, then mosaic the result.
5. Split the merged surface into spatial tiles and write embedded-texture
   GLB-in-B3DM files plus a georeferenced tileset.json under
   ``<project>/odm_3dtiles``.

The result is a real photo-textured terrain surface derived only from the
staged source imagery; it is not a CUDA PatchMatch dense mesh or a prebuilt
sample tileset.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Shapely's projected regions and numeric grids are only needed by the local
# launcher; heavy optional dependencies are imported inside functions so the
# base MineTiles CLI and its unit tests keep their light footprint.

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dng"}


class LauncherError(RuntimeError):
    """Raised when local reconstruction inputs or outputs are unusable."""


@dataclass
class LauncherOptions:
    resolution: int = 1600
    grid_step: float = 2.0
    tex_res: float = 0.5
    tile_size: float = 256.0
    blend_height: float = 24.0
    blend_color: float = 18.0
    jpeg_quality: int = 88
    erosion_m: float = 1.5
    max_features: int = 4096
    threads: int = field(default_factory=lambda: min(8, os.cpu_count() or 1))
    sequential_threshold: int = 220
    coverage_threshold: float = 0.995


@dataclass
class FlightInput:
    id: str
    kind: str
    captured_at: str
    region_geometry: dict[str, Any] | None
    images: list[Path]


@dataclass
class GeoFrame:
    lat0: float
    lon0: float
    ecef0: Any
    east: Any
    north: Any
    up: Any
    rm: Any
    forward: Any
    inverse: Any

    def lonlat_to_ecef(self, lon, lat, alt):
        import numpy as np

        return np.array(self.forward.transform(lon, lat, alt), dtype=np.float64)

    def ecef_to_enu(self, ecef):
        return self.rm @ (ecef - self.ecef0)

    def lonlat_to_enu(self, lon, lat, alt=0.0):
        return self.ecef_to_enu(self.lonlat_to_ecef(lon, lat, alt))

    def enu_to_lonlat(self, east: float, north: float, up: float = 0.0):
        point = (
            self.ecef0
            + float(east) * self.east
            + float(north) * self.north
            + float(up) * self.up
        )
        lon, lat, alt = self.inverse.transform(*point)
        return float(lon), float(lat), float(alt)


@dataclass
class SharedGrid:
    xs: Any
    ys: Any
    step: float
    tx: float
    tex_ox: float
    tex_oy: float
    nx_tex: int
    ny_tex: int


@dataclass
class EpochModel:
    flight: FlightInput
    cameras: list[dict[str, Any]]
    points_enu: Any
    colors: Any
    hull: Any
    region: Any | None
    stats: dict[str, Any]


@dataclass
class EpochSurface:
    flight_id: str
    kind: str
    xs: Any
    ys: Any
    zz: Any
    tx: float
    tex_ox: float
    tex_oy: float
    tex: Any
    cov: Any
    hull: Any
    region: Any | None


# ---------------------------------------------------------------------------
# Context, EXIF, and geometry helpers
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LauncherError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise LauncherError(f"Expected a JSON object in {path}")
    return data


def _is_supported_image(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES


def load_project_inputs(project_path: Path, project_name: str):
    """Read staging context and return ``(project_dir, flights, anchor)``."""
    project_dir = Path(project_path) / project_name
    images_dir = project_dir / "images"
    if not images_dir.is_dir():
        raise LauncherError(f"Staged images directory not found: {images_dir}")
    context_path = project_dir / "minetiles" / "context.json"
    if context_path.is_file():
        context = _read_json(context_path)
    else:
        files = sorted(path for path in images_dir.iterdir() if _is_supported_image(path))
        context = {
            "version": 1,
            "kind": "image-directory",
            "flights": [{"id": "baseline", "kind": "baseline", "captured_at": ""}],
            "included": [
                {"flight_id": "baseline", "source": path.name, "staged_name": path.name}
                for path in files
            ],
            "anchor": None,
        }
    if context.get("version") != 1:
        raise LauncherError(f"Unsupported local context version in {context_path}")

    raw_flights = context.get("flights") or []
    included = context.get("included") or []
    if not isinstance(raw_flights, list) or not isinstance(included, list):
        raise LauncherError(f"Malformed local context: {context_path}")

    flight_order: list[dict[str, Any]] = []
    images_by_flight: dict[str, list[Path]] = {}
    for raw in raw_flights:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            raise LauncherError(f"Malformed flight entry in {context_path}")
        flight_id = raw["id"]
        images: list[Path] = []
        for record in included:
            if not isinstance(record, dict):
                continue
            record_flight = record.get("flight_id", "baseline")
            if record_flight != flight_id:
                continue
            staged_name = record.get("staged_name")
            if not isinstance(staged_name, str):
                raise LauncherError(f"Malformed staged image record for {flight_id}")
            image_path = images_dir / staged_name
            if not image_path.is_file():
                raise LauncherError(f"Staged image missing: {image_path}")
            images.append(image_path)
        flight_order.append(raw)
        images_by_flight[flight_id] = images

    if not flight_order:
        # Standalone fallback when flights were omitted from a hand-written context.
        files = sorted(path for path in images_dir.iterdir() if _is_supported_image(path))
        flight_order = [{"id": "baseline", "kind": "baseline", "captured_at": ""}]
        images_by_flight = {"baseline": files}

    flights: list[FlightInput] = []
    for raw in flight_order:
        flight_id = raw["id"]
        kind = raw.get("kind", "baseline")
        if kind not in {"baseline", "update"}:
            raise LauncherError(f"Unsupported flight kind for {flight_id}: {kind!r}")
        images = images_by_flight.get(flight_id, [])
        if not images:
            print(f"[local-odm] skipping flight {flight_id}: no staged images", flush=True)
            continue
        region = raw.get("region")
        if kind == "update" and region is None:
            region_path = project_dir / "minetiles" / "regions" / f"{flight_id}.geojson"
            if region_path.is_file():
                region = _read_json(region_path)
        if kind == "update" and not isinstance(region, dict):
            raise LauncherError(f"Update flight {flight_id} has no region geometry")
        flights.append(
            FlightInput(
                id=flight_id,
                kind=kind,
                captured_at=str(raw.get("captured_at") or ""),
                region_geometry=region if isinstance(region, dict) else None,
                images=images,
            )
        )

    baselines = [flight for flight in flights if flight.kind == "baseline"]
    if len(baselines) != 1:
        raise LauncherError(
            f"Expected exactly one baseline flight with staged images, found {len(baselines)}"
        )
    baseline = baselines[0]
    updates = sorted(
        (flight for flight in flights if flight.kind == "update"),
        key=lambda item: (item.captured_at, item.id),
    )
    ordered = [baseline, *updates]

    anchor_raw = context.get("anchor")
    anchor = None
    if isinstance(anchor_raw, dict):
        try:
            lat0 = float(anchor_raw["lat"])
            lon0 = float(anchor_raw["lon"])
        except (KeyError, TypeError, ValueError):
            lat0 = lon0 = float("nan")
        if math.isfinite(lat0) and math.isfinite(lon0):
            anchor = (lat0, lon0)
    return project_dir, ordered, anchor


def read_exif_info(path: Path) -> dict[str, Any]:
    """Read WGS84 GPS, capture time, and focal/sensor geometry from EXIF."""
    from PIL import Image

    with Image.open(path) as image:
        exif = image.getexif()
        gps = exif.get_ifd(34853)
        sub = exif.get_ifd(34665)
        size = image.size
        orientation = int(exif.get(274, sub.get(274, 1)) or 1)
    if not gps or 2 not in gps or 4 not in gps:
        raise ValueError(f"No EXIF GPS in {path.name}")

    def dms(value, ref) -> float:
        degrees, minutes, seconds = (float(item) for item in value)
        result = degrees + minutes / 60.0 + seconds / 3600.0
        if isinstance(ref, bytes):
            ref = ref.decode("ascii", "ignore")
        if str(ref).strip().upper() in {"S", "W"}:
            result = -result
        return result

    lat = dms(gps[2], gps.get(1, "N"))
    lon = dms(gps[4], gps.get(3, "E"))
    if 6 not in gps:
        raise ValueError(f"No EXIF GPS altitude in {path.name}")
    alt = float(gps[6])
    capture = str(sub.get(36867) or exif.get(306) or "")

    focal = None
    ratio = None
    try:
        focal = float(sub.get(37386) or exif.get(37386))
        fpx = float(sub.get(41486) or exif.get(41486))
        unit = int(sub.get(41488) or exif.get(41488) or 2)
        width = int(sub.get(40962) or exif.get(40962) or size[0])
        unit_to_mm = {2: 25.4, 3: 10.0, 4: 1.0, 5: 0.001}
        to_mm = unit_to_mm.get(unit)
        if fpx > 0 and width > 0 and to_mm is not None:
            sensor_width_mm = width / fpx * to_mm
            ratio = focal / sensor_width_mm
            if not (0.2 <= ratio <= 2.5):
                ratio = None
    except (TypeError, ValueError, ZeroDivisionError):
        ratio = None
    return {
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "capture": capture,
        "focal_mm": focal,
        "focal_ratio": ratio,
        "width": size[0],
        "height": size[1],
        "orientation": orientation,
    }


def make_geo_frame(lat0: float, lon0: float) -> GeoFrame:
    import numpy as np
    from pyproj import Transformer

    forward = Transformer.from_crs("EPSG:4326", "EPSG:4978", always_xy=True)
    inverse = Transformer.from_crs("EPSG:4978", "EPSG:4326", always_xy=True)
    ecef0 = np.array(forward.transform(lon0, lat0, 0.0), dtype=np.float64)
    lat = math.radians(lat0)
    lon = math.radians(lon0)
    east = np.array([-math.sin(lon), math.cos(lon), 0.0], dtype=np.float64)
    north = np.array(
        [-math.sin(lat) * math.cos(lon), -math.sin(lat) * math.sin(lon), math.cos(lat)],
        dtype=np.float64,
    )
    up = np.array(
        [math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat)],
        dtype=np.float64,
    )
    rm = np.vstack([east, north, up])
    return GeoFrame(lat0, lon0, ecef0, east, north, up, rm, forward, inverse)


def resolve_anchor(flights: list[FlightInput], configured: tuple[float, float] | None):
    if configured is not None:
        return configured
    lats: list[float] = []
    lons: list[float] = []
    for flight in flights:
        for path in flight.images:
            try:
                info = read_exif_info(path)
            except Exception:
                continue
            lats.append(info["lat"])
            lons.append(info["lon"])
    if not lats:
        raise LauncherError(
            "No anchor configured and no EXIF GPS positions are available for staged images"
        )
    return (sum(lats) / len(lats), sum(lons) / len(lons))


def _region_geometry_enu(geometry: dict[str, Any], geo: GeoFrame):
    """Project a GeoJSON Polygon/MultiPolygon (lon/lat) to local ENU."""
    from shapely.geometry import MultiPolygon, Polygon
    from shapely.ops import unary_union

    raw_polygons: list[Any] = []

    def collect(obj: Any) -> None:
        if not isinstance(obj, dict):
            raise LauncherError("Region GeoJSON object must be a mapping")
        kind = obj.get("type")
        if kind == "Feature":
            collect(obj.get("geometry"))
        elif kind == "FeatureCollection":
            for feature in obj.get("features") or []:
                collect(feature)
        elif kind == "Polygon":
            raw_polygons.append(obj.get("coordinates"))
        elif kind == "MultiPolygon":
            raw_polygons.extend(obj.get("coordinates") or [])
        else:
            raise LauncherError(f"Unsupported region GeoJSON type: {kind!r}")

    collect(geometry)
    if not raw_polygons:
        raise LauncherError("Region geometry contains no polygon")
    polygons = []
    for raw in raw_polygons:
        if not raw:
            continue
        rings = []
        for ring in raw:
            coords = []
            for point in ring:
                enu = geo.lonlat_to_enu(float(point[0]), float(point[1]), 0.0)
                coords.append((float(enu[0]), float(enu[1])))
            if coords:
                rings.append(coords)
        if not rings:
            continue
        polygon = Polygon(rings[0], rings[1:])
        if not polygon.is_valid:
            polygon = polygon.buffer(0)
        if not polygon.is_empty:
            polygons.append(polygon)
    if not polygons:
        raise LauncherError("Region geometry projected to an empty polygon")
    merged = polygons[0] if len(polygons) == 1 else unary_union(polygons)
    if isinstance(merged, MultiPolygon):
        merged = max(merged.geoms, key=lambda item: item.area)
    if merged.is_empty or merged.area <= 0:
        raise LauncherError("Region geometry has zero area")
    return merged


def _umeyama(src, dst):
    import numpy as np

    mu_src = src.mean(axis=0)
    mu_dst = dst.mean(axis=0)
    xs = src - mu_src
    xd = dst - mu_dst
    covariance = xs.T @ xd / len(src)
    u, singular, vt = np.linalg.svd(covariance)
    signs = np.ones(3)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        signs[-1] = -1.0
    rotation = vt.T @ np.diag(signs) @ u.T
    scale = float((singular * signs).sum() / (xs**2).sum() * len(src))
    translation = mu_dst - scale * rotation @ mu_src
    return scale, rotation, translation


# ---------------------------------------------------------------------------
# Sparse reconstruction
# ---------------------------------------------------------------------------


def _prepare_resized_images(
    images: list[Path], images_dir: Path, resolution: int
) -> tuple[list[Path], list[dict[str, Any]], list[str]]:
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    images_dir.mkdir(parents=True, exist_ok=True)
    prepared: list[Path] = []
    exif_records: list[dict[str, Any]] = []
    skipped: list[str] = []
    for path in images:
        try:
            info = read_exif_info(path)
        except Exception as exc:
            info = {"error": str(exc)}
        record = {"name": path.name, "path": path, **info}
        exif_records.append(record)
        try:
            with Image.open(path) as image:
                image.load()
                image.thumbnail((resolution, resolution))
                image.save(images_dir / path.name, quality=93)
            prepared.append(path)
        except Exception as exc:
            skipped.append(f"{path.name}: {exc}")
    return prepared, exif_records, skipped


def _run_sfm(
    images_dir: Path,
    sparse_parent: Path,
    db_path: Path,
    focal_ratio: float,
    options: LauncherOptions,
) -> Path:
    """Extract features, match, and incrementally map one flight on CPU."""
    from PIL import Image
    import pycolmap

    first_image = next(iter(sorted(images_dir.glob("*"))), None)
    if first_image is None:
        raise LauncherError(f"No resized images available in {images_dir}")
    with Image.open(first_image) as image:
        width, height = image.size
    focal = width * focal_ratio

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    reader = pycolmap.ImageReaderOptions()
    reader.camera_model = "SIMPLE_RADIAL"
    reader.camera_params = f"{focal},{width / 2.0},{height / 2.0},0"
    extraction = pycolmap.FeatureExtractionOptions()
    extraction.use_gpu = False
    extraction.num_threads = options.threads
    extraction.max_image_size = options.resolution
    extraction.sift.max_num_features = options.max_features

    started = time.time()
    pycolmap.extract_features(
        db_path,
        images_dir,
        [],
        camera_mode=pycolmap.CameraMode.SINGLE,
        reader_options=reader,
        extraction_options=extraction,
        device=pycolmap.Device.cpu,
    )
    print(f"[local-odm]   extract {time.time() - started:.1f}s", flush=True)

    matching = pycolmap.FeatureMatchingOptions()
    matching.use_gpu = False
    matching.num_threads = options.threads
    image_count = len([p for p in images_dir.iterdir() if p.is_file()])
    started = time.time()
    if image_count > options.sequential_threshold:
        try:
            pairing = pycolmap.SequentialPairingOptions()
            pairing.overlap = 15
            pairing.quadratic_overlap = True
            pairing.loop_detection = True
            pycolmap.match_sequential(
                db_path,
                matching_options=matching,
                pairing_options=pairing,
                device=pycolmap.Device.cpu,
            )
            match_mode = "sequential"
        except Exception as exc:  # pragma: no cover - depends on pycolmap build
            print(
                f"[local-odm]   sequential matching unavailable ({exc}); using exhaustive",
                flush=True,
            )
            pycolmap.match_exhaustive(
                db_path,
                matching_options=matching,
                pairing_options=pycolmap.ExhaustivePairingOptions(),
                device=pycolmap.Device.cpu,
            )
            match_mode = "exhaustive"
    else:
        pycolmap.match_exhaustive(
            db_path,
            matching_options=matching,
            pairing_options=pycolmap.ExhaustivePairingOptions(),
            device=pycolmap.Device.cpu,
        )
        match_mode = "exhaustive"
    print(
        f"[local-odm]   match ({match_mode}, {image_count} images) {time.time() - started:.1f}s",
        flush=True,
    )

    sparse_dir = sparse_parent / "sparse"
    if sparse_dir.exists():
        shutil.rmtree(sparse_dir)
    sparse_dir.mkdir(parents=True)
    pipeline = pycolmap.IncrementalPipelineOptions()
    pipeline.num_threads = options.threads
    pipeline.multiple_models = False
    pipeline.image_path = images_dir
    started = time.time()
    models = pycolmap.incremental_mapping(db_path, images_dir, sparse_dir, pipeline)
    print(f"[local-odm]   map {time.time() - started:.1f}s", flush=True)
    if not models:
        raise LauncherError("pycolmap did not produce a sparse reconstruction")
    best_id = max(models, key=lambda key: models[key].num_reg_images())
    model_dir = sparse_dir / str(best_id)
    print(
        f"[local-odm]   sparse model {best_id}: {models[best_id].num_reg_images()} images, "
        f"{models[best_id].num_points3D()} points",
        flush=True,
    )
    return model_dir


def reconstruct_flight(
    flight: FlightInput,
    project_dir: Path,
    sfm_root: Path,
    options: LauncherOptions,
    geo: GeoFrame,
) -> EpochModel:
    """Run SfM and georeferencing for one staged flight."""
    from PIL import Image
    from pycolmap import Reconstruction
    import numpy as np

    flight_slug = flight.id.replace("/", "_")
    work_dir = sfm_root / flight_slug
    if work_dir.exists():
        shutil.rmtree(work_dir)
    images_dir = work_dir / "images"
    work_dir.mkdir(parents=True)
    print(
        f"[local-odm] flight {flight.id} ({flight.kind}): {len(flight.images)} images",
        flush=True,
    )

    prepared, exif_records, skipped = _prepare_resized_images(
        flight.images, images_dir, options.resolution
    )
    exif_by_name = {record["name"]: record for record in exif_records}
    ratios = [
        record["focal_ratio"]
        for record in exif_records
        if isinstance(record.get("focal_ratio"), (int, float))
        and math.isfinite(float(record["focal_ratio"]))
    ]
    focal_ratio = float(np.median(ratios)) if ratios else 0.8
    if not ratios:
        print(f"[local-odm]   focal ratio unavailable; using fallback {focal_ratio}", flush=True)
    if len(prepared) < 2:
        raise LauncherError(
            f"Flight {flight.id} has fewer than two readable images after resizing"
        )
    print(
        f"[local-odm]   prepared {len(prepared)} images at {options.resolution}px, "
        f"focal ratio {focal_ratio:.5f}, skipped {len(skipped)}",
        flush=True,
    )

    model_dir = _run_sfm(
        images_dir,
        work_dir,
        work_dir / "database.db",
        focal_ratio,
        options,
    )
    reconstruction = Reconstruction()
    reconstruction.read(str(model_dir))

    # Umeyama alignment from SfM camera centres to EXIF WGS84 ECEF GPS.
    registered_names: list[str] = []
    sfm_centres = []
    gps_ecef = []
    for image in reconstruction.images.values():
        if not image.has_pose:
            continue
        record = exif_by_name.get(image.name)
        if not record or "lat" not in record or "lon" not in record or "alt" not in record:
            print(f"[local-odm]   no EXIF GPS for registered image {image.name}", flush=True)
            continue
        registered_names.append(image.name)
        sfm_centres.append(np.asarray(image.projection_center(), dtype=np.float64))
        gps_ecef.append(geo.lonlat_to_ecef(record["lon"], record["lat"], record["alt"]))
    if len(registered_names) < 3:
        raise LauncherError(
            f"Flight {flight.id}: fewer than 3 registered cameras have EXIF GPS"
        )
    sfm_centres = np.asarray(sfm_centres, dtype=np.float64)
    gps_ecef = np.asarray(gps_ecef, dtype=np.float64)
    scale, rotation, translation = _umeyama(sfm_centres, gps_ecef)
    matrix_a = geo.rm @ rotation
    matrix_b = geo.rm @ (translation - geo.ecef0)

    def sfm_to_enu(points):
        return scale * (np.asarray(points, dtype=np.float64) @ matrix_a.T) + matrix_b

    cameras_enu = sfm_to_enu(sfm_centres)
    gps_enu = np.asarray([geo.ecef_to_enu(point) for point in gps_ecef])
    residuals = np.linalg.norm(cameras_enu - gps_enu, axis=1)
    rms = float(np.sqrt(np.mean(residuals**2)))
    median = float(np.median(residuals))
    print(
        f"[local-odm]   georeferenced {len(registered_names)} cameras: "
        f"RMS {rms:.2f} m, median {median:.2f} m, scale {scale:.5f}",
        flush=True,
    )

    cameras: list[dict[str, Any]] = []
    for name in registered_names:
        image = reconstruction.images[
            next(key for key, value in reconstruction.images.items() if value.name == name)
        ]
        record = exif_by_name[name]
        camera = reconstruction.camera(image.camera_id)
        path = next(p for p in flight.images if p.name == name)
        with Image.open(path) as real_image:
            width, height = real_image.size
        sx = width / float(camera.width)
        sy = height / float(camera.height)
        params = list(camera.params)
        focal = params[0] * sx
        cx = params[1] * sx
        cy = params[2] * sy
        cam_from_world = image.cam_from_world()
        rotation_cam = np.asarray(cam_from_world.rotation.matrix(), dtype=np.float64)
        rotation_world = rotation_cam @ matrix_a.T
        centre = sfm_to_enu(np.asarray(image.projection_center()).reshape(1, 3))[0]
        cameras.append(
            {
                "name": name,
                "path": path,
                "width": int(width),
                "height": int(height),
                "f": float(focal),
                "cx": float(cx),
                "cy": float(cy),
                "R": rotation_world,
                "C": centre.astype(np.float64),
                "lat": float(record["lat"]),
                "lon": float(record["lon"]),
                "alt": float(record["alt"]),
            }
        )

    points = []
    colors = []
    for point in reconstruction.points3D.values():
        track_length = len(point.track.elements)
        if float(point.error) >= 1.5 or track_length < 3:
            continue
        points.append(np.asarray(point.xyz, dtype=np.float64))
        colors.append(np.asarray(point.color, dtype=np.uint8))
    if len(points) < 50:
        raise LauncherError(f"Flight {flight.id}: too few sparse points for terrain ({len(points)})")
    points_enu = sfm_to_enu(np.asarray(points, dtype=np.float64))
    colors_array = np.asarray(colors, dtype=np.uint8)

    # Robustly reject vertical outliers against the local median height.
    cell = 8.0
    keys = np.floor(points_enu[:, :2] / cell).astype(np.int64)
    _, inverse, counts = np.unique(keys, axis=0, return_inverse=True, return_counts=True)
    median_z = np.empty(len(counts), dtype=np.float64)
    for index in range(len(counts)):
        median_z[index] = np.median(points_enu[inverse == index, 2])
    deviations = np.abs(points_enu[:, 2] - median_z[inverse])
    threshold = max(6.0, 5.0 * float(np.median(deviations)))
    keep = deviations <= threshold
    points_enu = points_enu[keep]
    colors_array = colors_array[keep]
    print(
        f"[local-odm]   sparse cloud kept {len(points_enu)} pts, "
        f"z {points_enu[:, 2].min():.1f}..{points_enu[:, 2].max():.1f}, "
        f"xy [{points_enu[:, 0].min():.0f},{points_enu[:, 0].max():.0f}] x "
        f"[{points_enu[:, 1].min():.0f},{points_enu[:, 1].max():.0f}]",
        flush=True,
    )

    import shapely
    from shapely.geometry import MultiPoint

    try:
        hull = shapely.concave_hull(MultiPoint(points_enu[:, :2]), ratio=0.12)
    except Exception:
        hull = MultiPoint(points_enu[:, :2]).convex_hull
    if hull.geom_type == "MultiPolygon":
        hull = max(hull.geoms, key=lambda item: item.area)
    hull = hull.buffer(2.0)

    region = None
    if flight.region_geometry is not None:
        region = _region_geometry_enu(flight.region_geometry, geo)
        missing = region.difference(hull)
        stats_note = (
            f"region {region.area:.0f} m2; outside cloud hull {missing.area:.1f} m2"
        )
        print(f"[local-odm]   {stats_note}", flush=True)

    stats = {
        "flight_id": flight.id,
        "kind": flight.kind,
        "captured_at": flight.captured_at,
        "input_images": len(flight.images),
        "prepared_images": len(prepared),
        "skipped_images": skipped,
        "registered_cameras": len(registered_names),
        "focal_ratio": focal_ratio,
        "alignment_rms_m": rms,
        "alignment_median_m": median,
        "alignment_scale": scale,
        "sparse_points_input": reconstruction.num_points3D(),
        "sparse_points_used": int(len(points_enu)),
        "hull_area_m2": float(hull.area),
    }
    return EpochModel(
        flight=flight,
        cameras=cameras,
        points_enu=points_enu,
        colors=colors_array,
        hull=hull,
        region=region,
        stats=stats,
    )


# ---------------------------------------------------------------------------
# Terrain grid and photo texturing
# ---------------------------------------------------------------------------


def create_shared_grid(models: list[EpochModel], options: LauncherOptions) -> SharedGrid:
    import numpy as np

    baseline = next(model for model in models if model.flight.kind == "baseline")
    bounds = [baseline.hull.bounds]
    for model in models:
        if model.flight.kind == "update":
            if model.region is None:
                raise LauncherError(f"Update flight {model.flight.id} has no projected region")
            bounds.append(model.region.bounds)
    xmin = min(item[0] for item in bounds)
    ymin = min(item[1] for item in bounds)
    xmax = max(item[2] for item in bounds)
    ymax = max(item[3] for item in bounds)
    step = float(options.grid_step)
    tx = float(options.tex_res)
    if step <= 0 or tx <= 0:
        raise LauncherError("grid step and texture resolution must be positive")

    gx0 = math.floor(xmin / step) * step
    gx1 = math.ceil(xmax / step) * step
    gy0 = math.floor(ymin / step) * step
    gy1 = math.ceil(ymax / step) * step
    xs = np.arange(gx0, gx1 + step * 0.5, step, dtype=np.float64)
    ys = np.arange(gy0, gy1 + step * 0.5, step, dtype=np.float64)
    if xs[-1] < xmax - 1e-9:
        xs = np.append(xs, xs[-1] + step)
    if ys[-1] < ymax - 1e-9:
        ys = np.append(ys, ys[-1] + step)
    tex_ox = math.floor(xmin / tx) * tx
    tex_oy = math.floor(ymin / tx) * tx
    nx_tex = max(1, int(math.ceil((xmax - tex_ox) / tx)))
    ny_tex = max(1, int(math.ceil((ymax - tex_oy) / tx)))
    return SharedGrid(
        xs=xs,
        ys=ys,
        step=step,
        tx=tx,
        tex_ox=tex_ox,
        tex_oy=tex_oy,
        nx_tex=nx_tex,
        ny_tex=ny_tex,
    )


def _smoothstep(weights):
    import numpy as np

    clipped = np.clip(weights, 0.0, 1.0)
    return clipped * clipped * (3.0 - 2.0 * clipped)


def _interpolate_height(xs, ys, zz, query_x, query_y):
    """Bilinear lookup on a regular grid whose row index follows ``ys``."""
    import numpy as np

    fx = (query_x - xs[0]) / (xs[1] - xs[0])
    fy = (query_y - ys[0]) / (ys[1] - ys[0])
    ix = np.clip(np.floor(fx).astype(np.int64), 0, len(xs) - 2)
    iy = np.clip(np.floor(fy).astype(np.int64), 0, len(ys) - 2)
    ax = np.clip(fx - ix, 0.0, 1.0)
    ay = np.clip(fy - iy, 0.0, 1.0)
    z00 = zz[iy, ix]
    z10 = zz[iy, ix + 1]
    z01 = zz[iy + 1, ix]
    z11 = zz[iy + 1, ix + 1]
    return (z00 * (1.0 - ax) + z10 * ax) * (1.0 - ay) + (
        z01 * (1.0 - ax) + z11 * ax
    ) * ay


def build_epoch_surface(
    model: EpochModel,
    grid: SharedGrid,
    options: LauncherOptions,
    work_dir: Path,
) -> EpochSurface:
    """Build one flight's height grid and photo-projected texture on the shared grid."""
    import numpy as np
    from PIL import Image
    from scipy.interpolate import LinearNDInterpolator, NearestNDInterpolator
    from scipy.ndimage import distance_transform_edt, gaussian_filter
    from scipy.spatial import Delaunay
    from shapely import contains_xy

    started = time.time()
    xs, ys = grid.xs, grid.ys
    tx, tex_ox, tex_oy = grid.tx, grid.tex_ox, grid.tex_oy
    nx_tex, ny_tex = grid.nx_tex, grid.ny_tex
    points = model.points_enu
    z = points[:, 2].astype(np.float64)

    grid_x, grid_y = np.meshgrid(xs, ys)
    try:
        triangulation = Delaunay(points[:, :2])
        linear = LinearNDInterpolator(triangulation, z)
        zz = linear(grid_x, grid_y)
        missing = ~np.isfinite(zz)
        if missing.any():
            nearest = NearestNDInterpolator(points[:, :2], z)
            zz[missing] = nearest(grid_x[missing], grid_y[missing])
    except Exception:
        nearest = NearestNDInterpolator(points[:, :2], z)
        zz = nearest(grid_x, grid_y)
    zz = np.asarray(gaussian_filter(zz.astype(np.float64), sigma=1.2), dtype=np.float32)

    # Texture only the area this flight owns: the whole baseline hull, or the
    # update region intersected with the update flight's cloud hull.
    clip_region = model.region if model.flight.kind == "update" else model.hull
    if clip_region is None:
        raise LauncherError(f"Update flight {model.flight.id} has no region")
    texturable = model.hull.intersection(clip_region)
    if texturable.is_empty or texturable.area <= 0:
        raise LauncherError(
            f"Flight {model.flight.id}: update region does not overlap its reconstructed cloud"
        )
    bxmin, bymin, bxmax, bymax = texturable.bounds
    margin_texels = 32
    c0 = max(0, int(math.floor((bxmin - tex_ox) / tx)) - margin_texels)
    c1 = min(nx_tex, int(math.ceil((bxmax - tex_ox) / tx)) + margin_texels)
    r0 = max(0, int(math.floor((bymin - tex_oy) / tx)) - margin_texels)
    r1 = min(ny_tex, int(math.ceil((bymax - tex_oy) / tx)) + margin_texels)
    if c1 <= c0 or r1 <= r0:
        raise LauncherError(f"Flight {model.flight.id}: empty texture window")
    cols = tex_ox + (np.arange(c0, c1) + 0.5) * tx
    rows = tex_oy + (np.arange(r0, r1) + 0.5) * tx
    tex_x, tex_y = np.meshgrid(cols, rows)
    clip_mask = contains_xy(texturable, tex_x, tex_y)
    if not clip_mask.any():
        raise LauncherError(
            f"Flight {model.flight.id}: region has no photo-texture grid texels"
        )
    tex_z = _interpolate_height(xs, ys, zz, tex_x, tex_y).astype(np.float64)

    rows_count, cols_count = tex_z.shape
    best_score = np.full((rows_count, cols_count), -1e9, dtype=np.float32)
    best_image = np.full((rows_count, cols_count), -1, dtype=np.int16)
    best_u = np.zeros((rows_count, cols_count), dtype=np.float32)
    best_v = np.zeros((rows_count, cols_count), dtype=np.float32)
    min_z = float(tex_z[clip_mask].min())

    for index, camera in enumerate(model.cameras):
        cx, cy, focal = camera["cx"], camera["cy"], camera["f"]
        width, height = camera["width"], camera["height"]
        centre = camera["C"]
        rotation = camera["R"]
        depth_estimate = max(10.0, float(centre[2]) - min_z + 20.0)
        radius = depth_estimate * max(width, height) / focal * 1.25
        candidate = (
            clip_mask
            & (np.abs(tex_x - centre[0]) < radius)
            & (np.abs(tex_y - centre[1]) < radius)
        )
        if not candidate.any():
            continue
        yy, xx = np.nonzero(candidate)
        points_3d = np.stack(
            [tex_x[yy, xx], tex_y[yy, xx], tex_z[yy, xx]], axis=1
        )
        camera_xyz = (points_3d - centre) @ rotation.T
        depth = camera_xyz[:, 2]
        valid = depth > 1.0
        if not valid.any():
            continue
        inv_depth = np.zeros_like(depth)
        inv_depth[valid] = 1.0 / depth[valid]
        u = focal * camera_xyz[:, 0] * inv_depth + cx
        v = focal * camera_xyz[:, 1] * inv_depth + cy
        r2 = ((u - cx) ** 2 + (v - cy) ** 2) / (focal * focal)
        visible = (
            valid
            & (u >= 0)
            & (u < width)
            & (v >= 0)
            & (v < height)
            & (r2 <= 0.30)
        )
        if not visible.any():
            continue
        by = yy[visible]
        bx = xx[visible]
        depth_v = depth[visible]
        score = (
            np.log(focal / depth_v)
            - 2.2 * r2[visible]
            - 0.25 * (depth_v / depth_estimate)
        )
        improve = score > best_score[by, bx]
        by = by[improve]
        bx = bx[improve]
        best_score[by, bx] = score[improve]
        best_image[by, bx] = index
        best_u[by, bx] = u[visible][improve]
        best_v[by, bx] = v[visible][improve]

    best = best_image >= 0
    print(
        f"[local-odm]   texturing {model.flight.id}: {int(clip_mask.sum())} clip texels, "
        f"{int(best.sum())} visible, {len(model.cameras)} cameras",
        flush=True,
    )
    if not best.any():
        raise LauncherError(f"Flight {model.flight.id}: no camera sees the surface")

    accumulator = np.zeros((rows_count, cols_count, 3), dtype=np.float32)
    weight_sum = np.zeros((rows_count, cols_count), dtype=np.float32)
    sigma_w = 0.16

    def bilinear(array, sample_u, sample_v):
        height_px, width_px = array.shape[:2]
        sample_u = np.clip(sample_u, 0.001, width_px - 1.001)
        sample_v = np.clip(sample_v, 0.001, height_px - 1.001)
        u0 = np.floor(sample_u).astype(np.int32)
        v0 = np.floor(sample_v).astype(np.int32)
        u1 = np.minimum(u0 + 1, width_px - 1)
        v1 = np.minimum(v0 + 1, height_px - 1)
        ax = (sample_u - u0).astype(np.float32)[:, None]
        ay = (sample_v - v0).astype(np.float32)[:, None]
        return (
            array[v0, u0] * (1.0 - ax) * (1.0 - ay)
            + array[v0, u1] * ax * (1.0 - ay)
            + array[v1, u0] * (1.0 - ax) * ay
            + array[v1, u1] * ax * ay
        )

    for index, camera in enumerate(model.cameras):
        cx, cy, focal = camera["cx"], camera["cy"], camera["f"]
        width, height = camera["width"], camera["height"]
        centre = camera["C"]
        rotation = camera["R"]
        depth_estimate = max(10.0, float(centre[2]) - min_z + 20.0)
        radius = depth_estimate * max(width, height) / focal * 1.25
        candidate = (
            clip_mask
            & (np.abs(tex_x - centre[0]) < radius)
            & (np.abs(tex_y - centre[1]) < radius)
        )
        if not candidate.any():
            continue
        yy, xx = np.nonzero(candidate)
        points_3d = np.stack(
            [tex_x[yy, xx], tex_y[yy, xx], tex_z[yy, xx]], axis=1
        )
        camera_xyz = (points_3d - centre) @ rotation.T
        depth = camera_xyz[:, 2]
        valid = depth > 1.0
        if not valid.any():
            continue
        inv_depth = np.zeros_like(depth)
        inv_depth[valid] = 1.0 / depth[valid]
        u = focal * camera_xyz[:, 0] * inv_depth + cx
        v = focal * camera_xyz[:, 1] * inv_depth + cy
        r2 = ((u - cx) ** 2 + (v - cy) ** 2) / (focal * focal)
        visible = (
            valid
            & (u >= 0)
            & (u < width)
            & (v >= 0)
            & (v < height)
            & (r2 <= 0.30)
        )
        if not visible.any():
            continue
        by = yy[visible]
        bx = xx[visible]
        uu = u[visible]
        vv = v[visible]
        depth_v = depth[visible]
        delta = np.maximum(best_score[by, bx] - (
            np.log(focal / depth_v)
            - 2.2 * r2[visible]
            - 0.25 * (depth_v / depth_estimate)
        ), 0.0)
        edge_width = min(width, height) * 0.07
        edge_distance = np.minimum.reduce(
            [uu, width - 1.0 - uu, vv, height - 1.0 - vv]
        )
        edge_weight = np.clip(edge_distance / edge_width, 0.0, 1.0)
        edge_weight = _smoothstep(edge_weight).astype(np.float32)
        selected = edge_weight > 0.002
        if not selected.any():
            continue
        by = by[selected]
        bx = bx[selected]
        uu = uu[selected]
        vv = vv[selected]
        delta = delta[selected]
        edge_weight = edge_weight[selected]
        weights = (np.exp(-delta / sigma_w) * edge_weight).astype(np.float32)
        with Image.open(camera["path"]) as source_image:
            pixels = np.asarray(source_image.convert("RGB"), dtype=np.float32)
        colors = bilinear(pixels, uu, vv)
        accumulator[by, bx] += colors * weights[:, None]
        weight_sum[by, bx] += weights

    coverage_local = weight_sum > 0
    texture_local = np.zeros((rows_count, cols_count, 3), dtype=np.uint8)
    if coverage_local.any():
        texture_local[coverage_local] = (
            accumulator[coverage_local] / weight_sum[coverage_local, None]
        ).round().clip(0, 255).astype(np.uint8)
    leftover = best & ~coverage_local
    if leftover.any():
        for index, camera in enumerate(model.cameras):
            mask = (best_image == index) & leftover
            if not mask.any():
                continue
            with Image.open(camera["path"]) as source_image:
                pixels = np.asarray(source_image.convert("RGB"))
            yy, xx = np.nonzero(mask)
            uu = np.clip(best_u[yy, xx].astype(np.int32), 0, camera["width"] - 1)
            vv = np.clip(best_v[yy, xx].astype(np.int32), 0, camera["height"] - 1)
            texture_local[yy, xx] = pixels[vv, uu]
            coverage_local[yy, xx] = True

    if not coverage_local.any():
        raise LauncherError(f"Flight {model.flight.id}: texture blending produced no pixels")
    # Fill the crop margin by nearest valid colour so tile borders never sample black.
    if (~coverage_local).any():
        nearest_indices = distance_transform_edt(
            ~coverage_local, return_distances=False, return_indices=True
        )
        texture_local = texture_local[nearest_indices[0], nearest_indices[1]]

    full_texture = np.zeros((ny_tex, nx_tex, 3), dtype=np.uint8)
    full_coverage = np.zeros((ny_tex, nx_tex), dtype=bool)
    full_texture[r0:r1, c0:c1] = texture_local
    full_coverage[r0:r1, c0:c1] = coverage_local

    work_dir.mkdir(parents=True, exist_ok=True)
    preview = full_texture[::-1].copy()
    preview[~full_coverage[::-1]] = np.array([18, 22, 30], dtype=np.uint8)
    Image.fromarray(preview).save(work_dir / "preview_ortho.jpg", quality=88)
    print(
        f"[local-odm]   surface {model.flight.id}: {int(full_coverage.sum())} covered texels "
        f"({full_coverage.mean() * 100:.1f}% of atlas), {time.time() - started:.1f}s",
        flush=True,
    )
    return EpochSurface(
        flight_id=model.flight.id,
        kind=model.flight.kind,
        xs=xs,
        ys=ys,
        zz=zz,
        tx=tx,
        tex_ox=tex_ox,
        tex_oy=tex_oy,
        tex=full_texture,
        cov=full_coverage,
        hull=model.hull,
        region=model.region,
    )


# ---------------------------------------------------------------------------
# Mosaic composition with feathered local updates
# ---------------------------------------------------------------------------


def _max_abs_pair_step(values, mask_inside) -> tuple[float, float]:
    """Return max/mean height step across x/y neighbour pairs crossing a mask."""
    import numpy as np

    steps = []
    for axis in (0, 1):
        diff_mask = mask_inside[:, :-1] != mask_inside[:, 1:] if axis == 1 else (
            mask_inside[:-1, :] != mask_inside[1:, :]
        )
        if axis == 1:
            diff = np.abs(values[:, 1:] - values[:, :-1])
        else:
            diff = np.abs(values[1:, :] - values[:-1, :])
        if diff_mask.any():
            steps.append(diff[diff_mask])
    if not steps:
        return 0.0, 0.0
    all_steps = np.concatenate(steps)
    return float(all_steps.max()), float(all_steps.mean())


def _region_step_stats(values, mask_inside) -> tuple[float, float]:
    """Return max/mean height step for every grid pair touching the region."""
    import numpy as np

    steps = []
    horizontal = mask_inside[:, :-1] | mask_inside[:, 1:]
    if horizontal.any():
        steps.append(np.abs(values[:, 1:] - values[:, :-1])[horizontal])
    vertical = mask_inside[:-1, :] | mask_inside[1:, :]
    if vertical.any():
        steps.append(np.abs(values[1:, :] - values[:-1, :])[vertical])
    if not steps:
        return 0.0, 0.0
    all_steps = np.concatenate(steps)
    return float(all_steps.max()), float(all_steps.mean())


def compose_surfaces(
    baseline: EpochSurface,
    updates: list[EpochSurface],
    options: LauncherOptions,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Overlay update surfaces with feathered heights and colours."""
    import numpy as np
    from scipy.ndimage import distance_transform_edt
    from shapely import contains_xy, distance, points as shapely_points

    xs, ys = baseline.xs, baseline.ys
    grid_x, grid_y = np.meshgrid(xs, ys)
    tx = baseline.tx
    tex_ox, tex_oy = baseline.tex_ox, baseline.tex_oy
    ny_tex, nx_tex = baseline.cov.shape
    tex_xs = tex_ox + (np.arange(nx_tex) + 0.5) * tx
    tex_ys = tex_oy + (np.arange(ny_tex) + 0.5) * tx
    tex_x, tex_y = np.meshgrid(tex_xs, tex_ys)

    merged_zz = baseline.zz.astype(np.float64).copy()
    merged_tex = baseline.tex.copy()
    merged_cov = baseline.cov.copy()
    baseline_zz = baseline.zz.astype(np.float64)
    baseline_tex = baseline.tex
    baseline_cov = baseline.cov
    baseline_adjacent_color = float(
        np.abs(
            np.diff(baseline_tex[::4, ::4].astype(np.float32), axis=1)
        ).mean()
    )

    metrics_by_update: list[dict[str, Any]] = []
    for update in updates:
        if update.region is None:
            raise LauncherError(f"Update {update.flight_id}: no region geometry")
        region = update.region
        region_nodes = contains_xy(region, grid_x, grid_y)
        if not region_nodes.any():
            raise LauncherError(
                f"Update {update.flight_id}: region contains no height grid nodes"
            )
        region_tex = contains_xy(region, tex_x, tex_y)
        if not region_tex.any():
            raise LauncherError(
                f"Update {update.flight_id}: region contains no texture texels"
            )

        # --- Height blend: distance to the region boundary drives a smooth
        # transition from the existing surface (w=0 at the boundary) to the
        # update surface (w=1 beyond blend_height inside the region).
        node_dist = np.zeros(region_nodes.shape, dtype=np.float64)
        node_dist[region_nodes] = distance(
            shapely_points(grid_x[region_nodes], grid_y[region_nodes]),
            region.boundary,
        ).astype(np.float64)
        height_weight = _smoothstep(node_dist / max(options.blend_height, 1e-6))
        height_weight = np.where(region_nodes, height_weight, 0.0)
        raw_delta = update.zz.astype(np.float64) - baseline_zz
        previous_zz = merged_zz.copy()
        merged_zz = np.where(
            region_nodes,
            previous_zz * (1.0 - height_weight) + update.zz * height_weight,
            previous_zz,
        )
        interior_nodes = region_nodes & (node_dist >= options.blend_height)
        if interior_nodes.any():
            delta_interior = raw_delta[interior_nodes]
            interior_median = float(np.median(delta_interior))
            interior_p05 = float(np.percentile(delta_interior, 5))
            interior_p95 = float(np.percentile(delta_interior, 95))
        else:
            interior_median = interior_p05 = interior_p95 = 0.0
        raw_boundary_mask = region_nodes & (node_dist <= max(2.0 * float(np.median(np.diff(xs))), 1e-6))
        offset = np.abs(raw_delta[raw_boundary_mask]) if raw_boundary_mask.any() else np.array([0.0])
        boundary_raw_p95 = float(np.percentile(offset, 95))
        boundary_raw_max = float(offset.max())
        merged_boundary_max_step, merged_boundary_mean_step = _max_abs_pair_step(
            merged_zz, region_nodes
        )
        baseline_boundary_max_step, baseline_boundary_mean_step = _max_abs_pair_step(
            baseline_zz, region_nodes
        )
        blended_area_max_step, blended_area_mean_step = _region_step_stats(
            merged_zz, region_nodes
        )
        baseline_area_max_step, baseline_area_mean_step = _region_step_stats(
            baseline_zz, region_nodes
        )

        # --- Texture blend.
        texel_dist = np.zeros(region_tex.shape, dtype=np.float64)
        # Distance for region texels only: keep the computation local.
        in_idx = np.nonzero(region_tex)
        texel_dist[in_idx] = distance(
            shapely_points(tex_x[in_idx], tex_y[in_idx]), region.boundary
        ).astype(np.float64)
        color_weight = _smoothstep(texel_dist / max(options.blend_color, 1e-6))
        color_weight = np.where(region_tex, color_weight, 0.0)

        update_cov = update.cov.astype(bool)
        previous_cov = merged_cov.copy()
        boundary_probe_tex = region_tex & (texel_dist <= tx * 2.0)
        both_boundary = boundary_probe_tex & previous_cov & update_cov
        if both_boundary.any():
            raw_color_delta = float(
                np.abs(
                    merged_tex[both_boundary].astype(np.float32)
                    - update.tex[both_boundary].astype(np.float32)
                ).mean()
            )
        else:
            raw_color_delta = 0.0

        blend_region = region_tex & update_cov & previous_cov
        only_update = region_tex & update_cov & ~previous_cov
        if blend_region.any():
            w = color_weight[blend_region][:, None].astype(np.float32)
            blended = (
                merged_tex[blend_region].astype(np.float32) * (1.0 - w)
                + update.tex[blend_region].astype(np.float32) * w
            )
            merged_tex[blend_region] = (
                np.clip(np.rint(blended), 0, 255).astype(np.uint8)
            )
        if only_update.any():
            merged_tex[only_update] = update.tex[only_update]
        merged_cov[region_tex] = update_cov[region_tex]

        # Seam colour difference across the final region boundary versus a
        # typical adjacent-pixel difference in the untouched baseline atlas.
        seam_diffs = []
        for axis in (1, 0):
            if axis == 1:
                crossing = region_tex[:, :-1] != region_tex[:, 1:]
                valid_pair = crossing & merged_cov[:, :-1] & merged_cov[:, 1:]
                diff = np.abs(
                    merged_tex[:, :-1].astype(np.float32)
                    - merged_tex[:, 1:].astype(np.float32)
                ).mean(axis=-1)
            else:
                crossing = region_tex[:-1, :] != region_tex[1:, :]
                valid_pair = crossing & merged_cov[:-1, :] & merged_cov[1:, :]
                diff = np.abs(
                    merged_tex[:-1, :].astype(np.float32)
                    - merged_tex[1:, :].astype(np.float32)
                ).mean(axis=-1)
            if valid_pair.any():
                seam_diffs.append(diff[valid_pair])
        seam_color_delta = (
            float(np.concatenate(seam_diffs).mean()) if seam_diffs else 0.0
        )
        seam_color_max = (
            float(np.concatenate(seam_diffs).max()) if seam_diffs else 0.0
        )

        region_coverage = float(merged_cov[region_tex].mean())
        band_tex = region_tex & (texel_dist <= max(options.blend_color, 6.0))
        band_coverage = float(merged_cov[band_tex].mean()) if band_tex.any() else 1.0
        band_baseline_coverage = (
            float(baseline_cov[band_tex].mean()) if band_tex.any() else 1.0
        )
        band_update_coverage = (
            float(update_cov[band_tex].mean()) if band_tex.any() else 1.0
        )
        outside_distance = distance_transform_edt(~region_tex, sampling=tx)
        outer_band = (~region_tex) & (outside_distance <= max(options.blend_color, 6.0))
        outer_coverage = (
            float(merged_cov[outer_band].mean()) if outer_band.any() else 1.0
        )
        holes_inside = int((~merged_cov[region_tex]).sum())
        if region_coverage < options.coverage_threshold:
            raise LauncherError(
                f"Update {update.flight_id}: region texture coverage "
                f"{region_coverage:.4f} is below {options.coverage_threshold:.4f} "
                f"({holes_inside} uncovered texels); refusing to publish a collapsed patch"
            )
        if band_coverage < options.coverage_threshold or outer_coverage < options.coverage_threshold:
            raise LauncherError(
                f"Update {update.flight_id}: boundary band coverage is incomplete "
                f"(inside {band_coverage:.4f}, outside {outer_coverage:.4f})"
            )

        all_delta = raw_delta[region_nodes]
        update_metric = {
            "flight_id": update.flight_id,
            "region_area_m2": float(region.area),
            "region_bounds_enu": [float(value) for value in region.bounds],
            "blend_height_m": float(options.blend_height),
            "blend_color_m": float(options.blend_color),
            "height_delta_m": {
                "all_region_median": float(np.median(all_delta)),
                "all_region_p05": float(np.percentile(all_delta, 5)),
                "all_region_p95": float(np.percentile(all_delta, 95)),
                "all_region_min": float(all_delta.min()),
                "all_region_max": float(all_delta.max()),
                "interior_median": interior_median,
                "interior_p05": interior_p05,
                "interior_p95": interior_p95,
            },
            "boundary_height": {
                "raw_mismatch_p95_m": boundary_raw_p95,
                "raw_mismatch_max_m": boundary_raw_max,
                "merged_max_step_m": merged_boundary_max_step,
                "merged_mean_step_m": merged_boundary_mean_step,
                "baseline_max_step_m": baseline_boundary_max_step,
                "baseline_mean_step_m": baseline_boundary_mean_step,
                "blended_area_max_step_m": blended_area_max_step,
                "blended_area_mean_step_m": blended_area_mean_step,
                "baseline_area_max_step_m": baseline_area_max_step,
                "baseline_area_mean_step_m": baseline_area_mean_step,
            },
            "color": {
                "raw_boundary_delta": raw_color_delta,
                "seam_delta": seam_color_delta,
                "seam_delta_max": seam_color_max,
                "baseline_adjacent_delta": baseline_adjacent_color,
            },
            "coverage": {
                "region_texels": int(region_tex.sum()),
                "region_coverage": region_coverage,
                "holes_inside_region": holes_inside,
                "boundary_band_coverage": band_coverage,
                "boundary_band_baseline_coverage": band_baseline_coverage,
                "boundary_band_update_coverage": band_update_coverage,
                "outer_band_coverage": outer_coverage,
            },
            "texels_blended": int(blend_region.sum()),
            "texels_update_only": int(only_update.sum()),
        }
        metrics_by_update.append(update_metric)
        print(
            f"[local-odm] composed update {update.flight_id}: coverage "
            f"{region_coverage:.4f}, seam color delta {seam_color_delta:.2f} "
            f"(baseline adjacent {baseline_adjacent_color:.2f}), "
            f"boundary height raw p95 {boundary_raw_p95:.2f} m, "
            f"merged step max {merged_boundary_max_step:.2f} m "
            f"(blended area max {blended_area_max_step:.2f} m vs baseline {baseline_area_max_step:.2f} m)",
            flush=True,
        )

    surface = {
        "xs": xs,
        "ys": ys,
        "zz": merged_zz.astype(np.float32),
        "tx": tx,
        "tex_ox": tex_ox,
        "tex_oy": tex_oy,
        "tex": merged_tex,
        "cov": merged_cov,
        "anchor": None,  # filled by caller
    }
    metrics = {
        "updates": metrics_by_update,
        "baseline_coverage_texels": int(baseline_cov.sum()),
        "merged_coverage_texels": int(merged_cov.sum()),
        "baseline_adjacent_color_delta": baseline_adjacent_color,
    }
    return surface, metrics


# ---------------------------------------------------------------------------
# Launcher orchestration and CLI
# ---------------------------------------------------------------------------


def _parse_extra_options(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(prog="minetiles-local-odm")
    parser.add_argument("--project-path", required=True)
    parser.add_argument("project")
    parser.add_argument("--3d-tiles", dest="three_d_tiles", action="store_true")
    parser.add_argument("--resolution", type=int, default=1600)
    parser.add_argument("--grid-step", type=float, default=2.0)
    parser.add_argument("--tex-res", type=float, default=0.5)
    parser.add_argument("--tile-size", type=float, default=256.0)
    parser.add_argument("--blend-height", type=float, default=24.0)
    parser.add_argument("--blend-color", type=float, default=18.0)
    parser.add_argument("--jpeg-quality", type=int, default=88)
    parser.add_argument("--erosion-m", type=float, default=1.5)
    parser.add_argument("--max-features", type=int, default=4096)
    parser.add_argument("--threads", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--sequential-threshold", type=int, default=220)
    parser.add_argument("--coverage-threshold", type=float, default=0.995)
    parser.add_argument("--fast-orthophoto", action="store_true")
    parser.add_argument("--skip-3dmodel", action="store_true")
    parser.add_argument("--skip-orthophoto", action="store_true")
    parser.add_argument("--feature-quality", default=None)
    parser.add_argument("--pc-quality", default=None)
    args, unknown = parser.parse_known_args(argv)
    return args, unknown


def run_local_odm(options: argparse.Namespace, unknown: list[str] | None = None) -> dict[str, Any]:
    """Execute the local reconstruction workflow and return a build summary."""
    started_all = time.time()
    project_dir, flights, configured_anchor = load_project_inputs(
        Path(options.project_path), options.project
    )
    if unknown:
        print(f"[local-odm] ignoring non-local ODM arguments: {unknown}", flush=True)
    if not getattr(options, "three_d_tiles", False):
        print("[local-odm] note: --3d-tiles not passed explicitly; exporting tiles anyway", flush=True)

    local_options = LauncherOptions(
        resolution=int(options.resolution),
        grid_step=float(options.grid_step),
        tex_res=float(options.tex_res),
        tile_size=float(options.tile_size),
        blend_height=float(options.blend_height),
        blend_color=float(options.blend_color),
        jpeg_quality=int(options.jpeg_quality),
        erosion_m=float(options.erosion_m),
        max_features=int(options.max_features),
        threads=int(options.threads),
        sequential_threshold=int(options.sequential_threshold),
        coverage_threshold=float(options.coverage_threshold),
    )
    if local_options.resolution < 400:
        raise LauncherError("resolution must be at least 400 pixels")
    if local_options.max_features < 500:
        raise LauncherError("max-features must be at least 500")

    anchor = resolve_anchor(flights, configured_anchor)
    geo = make_geo_frame(*anchor)
    print(
        f"[local-odm] project {project_dir}; {len(flights)} flight(s); "
        f"anchor lat={anchor[0]:.7f} lon={anchor[1]:.7f}",
        flush=True,
    )

    sfm_root = project_dir / "odm_sfm"
    sfm_root.mkdir(parents=True, exist_ok=True)
    models: list[EpochModel] = []
    for flight in flights:
        model = reconstruct_flight(flight, project_dir, sfm_root, local_options, geo)
        models.append(model)

    grid = create_shared_grid(models, local_options)
    print(
        f"[local-odm] shared grid: {len(grid.ys)}x{len(grid.xs)} nodes @ {grid.step} m; "
        f"atlas {grid.ny_tex}x{grid.nx_tex} @ {grid.tx} m",
        flush=True,
    )
    surfaces: list[EpochSurface] = []
    for model in models:
        slug = model.flight.id.replace("/", "_")
        surface = build_epoch_surface(
            model, grid, local_options, sfm_root / slug
        )
        surfaces.append(surface)

    baseline_surface = next(
        surface for surface in surfaces if surface.kind == "baseline"
    )
    update_surfaces = [surface for surface in surfaces if surface.kind == "update"]
    merged_surface, compose_metrics = compose_surfaces(
        baseline_surface, update_surfaces, local_options
    )
    merged_surface["anchor"] = anchor

    preview_dir = project_dir / "odm_preview"
    preview_dir.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    import numpy as np

    preview = merged_surface["tex"][::-1].copy()
    preview[~merged_surface["cov"][::-1]] = np.array([18, 22, 30], dtype=np.uint8)
    Image.fromarray(preview).save(preview_dir / "composed_ortho.jpg", quality=90)
    if len(surfaces) > 1:
        # Side-by-side flight previews for inspecting the update boundary.
        tiles = []
        for surface in surfaces:
            image = surface.tex[::-1].copy()
            image[~surface.cov[::-1]] = np.array([18, 22, 30], dtype=np.uint8)
            tiles.append(Image.fromarray(image))
        width_sum = sum(image.width for image in tiles)
        height_max = max(image.height for image in tiles)
        strip = Image.new("RGB", (width_sum, height_max), (18, 22, 30))
        offset = 0
        for image in tiles:
            strip.paste(image, (offset, 0))
            offset += image.width
        strip.save(preview_dir / "flight_surfaces.jpg", quality=88)

    out_dir = project_dir / "odm_3dtiles"
    from .local_tiles import write_b3dm_tileset
    from .tileset import validate_tileset

    tile_stats = write_b3dm_tileset(
        merged_surface,
        out_dir,
        tile_size=local_options.tile_size,
        erosion_m=local_options.erosion_m,
        jpeg_quality=local_options.jpeg_quality,
    )
    validation = validate_tileset(out_dir / "tileset.json", boundary=out_dir)

    summary: dict[str, Any] = {
        "schema_version": 1,
        "generator": "MineTiles local ODM-compatible launcher",
        "method": "CPU pycolmap sparse SfM + georeferenced 2.5D terrain height grid + "
        "full-resolution photo projection; feathered update mosaic; embedded-texture "
        "GLB-in-B3DM tiles",
        "limitations": "Not CUDA PatchMatch dense MVS; terrain is a 2.5D photo-textured "
        "heightfield without vertical wall geometry.",
        "project": str(project_dir),
        "anchor": {"lat": anchor[0], "lon": anchor[1]},
        "options": {
            "resolution": local_options.resolution,
            "grid_step": local_options.grid_step,
            "tex_res": local_options.tex_res,
            "tile_size": local_options.tile_size,
            "blend_height": local_options.blend_height,
            "blend_color": local_options.blend_color,
            "erosion_m": local_options.erosion_m,
            "coverage_threshold": local_options.coverage_threshold,
        },
        "flights": [model.stats for model in models],
        "compose": compose_metrics,
        "tiles": tile_stats,
        "validation": validation,
        "duration_seconds": round(time.time() - started_all, 3),
    }
    (project_dir / "local-build.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"[local-odm] wrote {out_dir / 'tileset.json'} with {tile_stats['tile_count']} "
        f"B3DM tiles ({tile_stats['b3dm_bytes']} bytes) in "
        f"{summary['duration_seconds']:.1f}s",
        flush=True,
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    args, unknown = _parse_extra_options(list(sys.argv[1:] if argv is None else argv))
    try:
        run_local_odm(args, unknown)
    except LauncherError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""End-to-end reconstruction orchestration with persistent run records."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

from . import catalog
from .config import Settings
from .errors import CommandError, ValidationError
from .fsutil import utc_now_iso, write_json_atomic
from .locking import FileLock
from .release import publish_release
from .runner import CommandResult, SubprocessRunner
from .runs import Run, create_run
from .tileset import validate_tileset

# ODM versions have used several output folder names for --3d-tiles. Root
# tileset candidates are checked first, then model-nested candidates, so both
# layouts produced by Obj2Tiles integrations are accepted.
_KNOWN_TILESET_PATHS = (
    "odm_3dtiles/tileset.json",
    "odm_3dtiles/model/tileset.json",
    "odm_3d_tiles/tileset.json",
    "odm_3d_tiles/model/tileset.json",
    "odm_tiles/tileset.json",
    "odm_tiles/model/tileset.json",
    "3d_tiles/tileset.json",
    "3d_tiles/model/tileset.json",
    "3d-tiles/tileset.json",
    "3d-tiles/model/tileset.json",
)

RunnerLike = Callable[..., CommandResult] | Any


def lock_path(settings: Settings) -> Path:
    return settings.published_dir / ".lock"


def build_odm_command(
    settings: Settings,
    datasets_dir: Path,
    extra_args: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Build the ODM invocation for Docker or a local ODM-compatible launcher."""
    odm = settings.odm
    datasets = Path(datasets_dir).expanduser().resolve()
    combined = [*odm.extra_args, *[str(item) for item in extra_args]]
    if odm.mode == "docker":
        command = [odm.docker_executable, "run", "--rm"]
        if odm.docker_user:
            command.extend(["--user", odm.docker_user])
        command.extend(
            [
                "-v",
                f"{datasets}:/datasets",
                odm.docker_image,
                "--project-path",
                "/datasets",
                odm.project_name,
                "--3d-tiles",
                *combined,
            ]
        )
        return command
    return [
        odm.local_executable,
        "--project-path",
        str(datasets),
        odm.project_name,
        "--3d-tiles",
        *combined,
    ]


def discover_odm_tileset(project_dir: Path) -> Path:
    """Locate the main tileset.json produced by ODM's 3D Tiles export."""
    project_dir = Path(project_dir)
    if not project_dir.is_dir():
        raise ValidationError(f"ODM project output directory not found: {project_dir}")
    for relative in _KNOWN_TILESET_PATHS:
        candidate = project_dir / relative
        if candidate.is_file():
            return candidate
    candidates = sorted(project_dir.rglob("tileset.json"))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ValidationError(
            f"ODM did not produce a 3D Tiles tileset.json under {project_dir}; "
            "verify that the ODM build supports --3d-tiles."
        )
    listed = ", ".join(str(path.relative_to(project_dir)) for path in candidates[:8])
    raise ValidationError(
        f"Multiple ambiguous tileset.json files found under {project_dir}: {listed}. "
        "Use an ODM/Obj2Tiles output layout with a single main tileset."
    )


def _stage_direct_images(
    source_images: Path,
    destination_images: Path,
    manifest_path: Path,
) -> dict[str, Any]:
    source_images = Path(source_images)
    if not source_images.is_dir():
        raise ValidationError(f"Images directory not found: {source_images}")
    files = catalog.list_images(source_images)
    if not files:
        raise ValidationError(f"No supported images found in {source_images}")
    destination_images = Path(destination_images)
    if destination_images.exists() and any(destination_images.iterdir()):
        raise ValidationError(f"Destination image directory is not empty: {destination_images}")
    destination_images.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    used: set[str] = set()
    for source in files:
        relative = source.relative_to(source_images).as_posix()
        name = relative.replace("/", "__")
        counter = 1
        while name in used:
            counter += 1
            name = f"{relative.replace('/', '__')}__{counter}"
        used.add(name)
        shutil.copy2(source, destination_images / name)
        records.append({"source": relative, "staged_name": name})
    manifest = {
        "kind": "image-directory",
        "version": 1,
        "generated_at": utc_now_iso(),
        "source_directory": str(source_images.resolve()),
        "included_count": len(records),
        "excluded_count": 0,
        "included": records,
        "excluded": [],
    }
    write_json_atomic(manifest_path, manifest)
    return manifest


def _write_local_context(
    project_dir: Path,
    source_manifest: dict[str, Any],
    effective_manifest: dict[str, Any],
    anchor: dict[str, float] | None,
) -> Path:
    """Write staging metadata consumed by the ODM-compatible local launcher.

    Docker ODM ignores this sidecar directory. The local launcher uses it to
    group flat staged images by catalog flight, apply update regions, and use a
    stable shared ENU anchor across builds.
    """
    context_dir = project_dir / "minetiles"
    context_dir.mkdir(parents=True, exist_ok=True)
    flight_entries: list[dict[str, Any]] = []
    for raw in source_manifest.get("flights") or []:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            continue
        entry: dict[str, Any] = {
            "id": raw["id"],
            "kind": raw.get("kind", "baseline"),
            "captured_at": raw.get("captured_at"),
        }
        geometry = raw.get("region_geometry")
        if isinstance(geometry, dict):
            entry["region"] = geometry
            regions_dir = context_dir / "regions"
            regions_dir.mkdir(parents=True, exist_ok=True)
            write_json_atomic(regions_dir / f"{raw['id']}.geojson", geometry)
        flight_entries.append(entry)
    if not flight_entries:
        flight_entries = [{"id": "baseline", "kind": "baseline", "captured_at": None}]
    included_entries: list[dict[str, Any]] = []
    for record in effective_manifest.get("included") or []:
        if not isinstance(record, dict) or not record.get("staged_name"):
            continue
        included_entries.append(
            {
                "flight_id": record.get("flight_id") or "baseline",
                "source": record.get("source") or record.get("staged_name"),
                "staged_name": record["staged_name"],
            }
        )
    context = {
        "version": 1,
        "generated_at": utc_now_iso(),
        "kind": source_manifest.get("kind"),
        "anchor": anchor,
        "flights": flight_entries,
        "included": included_entries,
    }
    path = context_dir / "context.json"
    write_json_atomic(path, context)
    return path


def _anchor_from_positions(positions: dict[str, catalog.Position]) -> dict[str, float] | None:
    if not positions:
        return None
    values = list(positions.values())
    return {
        "lat": sum(item.lat for item in values) / len(values),
        "lon": sum(item.lon for item in values) / len(values),
    }


def _catalog_anchor(settings: Settings, raw_flights: list[Any]) -> dict[str, float] | None:
    baseline_id = next(
        (
            item.get("id")
            for item in raw_flights
            if isinstance(item, dict) and item.get("kind") == "baseline"
        ),
        None,
    )
    if not baseline_id:
        return None
    flight = next(
        (item for item in catalog.list_flights(settings.imagery_dir) if item.id == baseline_id),
        None,
    )
    if flight is None:
        return None
    try:
        return _anchor_from_positions(catalog.flight_positions(settings.imagery_dir, flight))
    except Exception:
        return None


def _anchor_from_image_dir(images_dir: Path) -> dict[str, float] | None:
    positions: dict[str, catalog.Position] = {}
    try:
        for path in catalog.list_images(images_dir):
            position = catalog.read_exif_gps(path)
            if position is not None:
                positions[path.name] = position
    except Exception:
        return None
    return _anchor_from_positions(positions)


def _run_with(runner: RunnerLike, command: list[str], log_path: Path, timeout: float) -> CommandResult:
    if hasattr(runner, "run"):
        return runner.run(command, log_path, timeout)
    return runner(command, log_path, timeout)


def _write_stage_log(run: Run, stage_name: str, payload: dict[str, Any]) -> None:
    run.logs_dir.mkdir(parents=True, exist_ok=True)
    (run.logs_dir / f"{stage_name}.log").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _execute_build(
    *,
    settings: Settings,
    kind: str,
    publish: bool,
    label: str | None,
    extra_args: tuple[str, ...] | list[str],
    options: dict[str, Any],
    prepare: Callable[[Path, Path, Path], tuple[dict[str, Any], dict[str, Any]]],
    runner: RunnerLike | None,
) -> dict[str, Any]:
    """Shared locked build workflow used by catalog and direct-image builds.

    ``prepare(destination_images, manifest_path, run)`` must populate the image
    directory and return ``(effective_manifest, publish_source_manifest)``.
    """
    settings.published_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(lock_path(settings), settings.lock_timeout_seconds)
    with lock:
        run = create_run(settings.runs_dir, kind, options)
        work_run = settings.work_dir / run.run_id
        datasets = work_run / "datasets"
        project_dir = datasets / settings.odm.project_name
        images_dir = project_dir / "images"
        effective_manifest_path = work_run / "effective-images.json"

        active_runner: RunnerLike = runner if runner is not None else SubprocessRunner()
        try:
            datasets.mkdir(parents=True, exist_ok=True)
            images_dir.mkdir(parents=True, exist_ok=False)

            run.stage("prepare")
            effective_manifest, source_manifest = prepare(
                images_dir, effective_manifest_path, run
            )
            raw_flights = source_manifest.get("flights")
            if isinstance(raw_flights, list) and raw_flights:
                anchor = _catalog_anchor(settings, raw_flights)
            else:
                anchor = _anchor_from_image_dir(images_dir)
            context_path = _write_local_context(
                project_dir, source_manifest, effective_manifest, anchor
            )
            run.stage_ok(
                {
                    "included_images": effective_manifest.get("included_count", 0),
                    "excluded_images": effective_manifest.get("excluded_count", 0),
                    "manifest": str(effective_manifest_path),
                    "images_directory": str(images_dir),
                    "local_context": str(context_path),
                }
            )

            command = build_odm_command(settings, datasets, extra_args)
            run.stage("odm")
            odm_log = run.logs_dir / "odm.log"
            try:
                result = _run_with(
                    active_runner, command, odm_log, settings.odm.timeout_seconds
                )
            except CommandError as exc:
                if exc.log_path is None:
                    exc.log_path = odm_log
                raise
            run.stage_ok(
                {
                    "command": command,
                    "returncode": result.returncode,
                    "duration_seconds": round(result.duration_seconds, 3),
                    "log": str(odm_log),
                }
            )

            run.stage("validate")
            tileset = discover_odm_tileset(project_dir)
            report = validate_tileset(tileset, boundary=tileset.parent)
            _write_stage_log(run, "validate", report)
            run.stage_ok({"tileset": str(tileset), **report})

            release_manifest: dict[str, Any] | None = None
            if publish:
                run.stage("publish")
                release_manifest = publish_release(
                    tileset,
                    settings.published_dir,
                    label=label,
                    source_manifest=source_manifest,
                )
                publish_summary = {
                    "release_id": release_manifest["release_id"],
                    "published_at": release_manifest["published_at"],
                    "release_manifest": str(
                        settings.published_dir
                        / "releases"
                        / release_manifest["release_id"]
                        / "release.json"
                    ),
                    "files": len(release_manifest["files"]),
                }
                _write_stage_log(run, "publish", publish_summary)
                run.stage_ok(publish_summary)
            else:
                publish_summary = None

            outcome = {
                "run_id": run.run_id,
                "status": "succeeded",
                "run_directory": str(run.directory),
                "tileset": str(tileset),
                "validation": report,
                "release": publish_summary,
            }
            run.succeed(outcome)
            return outcome
        except BaseException as exc:
            run.fail(exc)
            raise


def run_catalog_build(
    settings: Settings,
    *,
    publish: bool = True,
    label: str | None = None,
    extra_args: tuple[str, ...] | list[str] = (),
    runner: RunnerLike | None = None,
) -> dict[str, Any]:
    """Select the effective archive imagery, reconstruct the full mine, publish."""

    def prepare(images_dir: Path, manifest_path: Path, run: Run):
        flights = catalog.list_flights(settings.imagery_dir)
        effective = catalog.materialize_effective_images(
            settings.imagery_dir, images_dir, manifest_path
        )
        flight_records: list[dict[str, Any]] = []
        for flight in flights:
            record = flight.to_dict()
            if flight.kind == "update" and flight.region:
                region = catalog.Region.from_geojson(
                    catalog.flight_dir(settings.imagery_dir, flight.id) / flight.region
                )
                record["region_geometry"] = region.to_geojson()
            flight_records.append(record)
        source_manifest = {
            "kind": "catalog-effective-images",
            "generated_at": utc_now_iso(),
            "flights": flight_records,
            "effective_images": effective,
        }
        return effective, source_manifest

    return _execute_build(
        settings=settings,
        kind="build",
        publish=publish,
        label=label,
        extra_args=extra_args,
        options={
            "publish": publish,
            "label": label,
            "extra_args": list(extra_args),
            "imagery_dir": str(settings.imagery_dir),
        },
        prepare=prepare,
        runner=runner,
    )


def run_standalone_reconstruction(
    settings: Settings,
    images: Path,
    *,
    publish: bool = False,
    label: str | None = None,
    extra_args: tuple[str, ...] | list[str] = (),
    runner: RunnerLike | None = None,
) -> dict[str, Any]:
    """Reconstruct a single image directory without the flight catalog."""
    images = Path(images)

    def prepare(images_dir: Path, manifest_path: Path, run: Run):
        manifest = _stage_direct_images(images, images_dir, manifest_path)
        source_manifest = {
            "kind": "image-directory",
            "generated_at": utc_now_iso(),
            "source_directory": str(images.resolve()),
            "images": manifest,
        }
        return manifest, source_manifest

    return _execute_build(
        settings=settings,
        kind="reconstruct",
        publish=publish,
        label=label,
        extra_args=extra_args,
        options={
            "publish": publish,
            "label": label,
            "extra_args": list(extra_args),
            "images": str(images),
        },
        prepare=prepare,
        runner=runner,
    )

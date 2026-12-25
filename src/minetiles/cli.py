"""Command-line interface for MineTiles."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import catalog
from .config import load_settings, write_default_config
from .errors import ConfigError, MineTilesError
from .locking import FileLock
from .pipeline import RunnerLike, lock_path, run_catalog_build, run_standalone_reconstruction
from .release import (
    active_release_id,
    list_releases,
    next_release_id,
    prune_releases,
    publish_release,
    read_state,
    rollback_release,
    verify_release,
)
from .runs import list_runs, load_run, read_stage_log
from .tileset import validate_tileset

__all__ = [
    "build_parser",
    "list_releases",
    "main",
    "next_release_id",
    "publish_release",
    "validate_tileset",
]


def _release_summary(manifest: dict[str, Any], settings=None) -> dict[str, Any]:
    release_id = manifest.get("release_id")
    active = manifest.get("active")
    if active is None and settings is not None and release_id:
        active = active_release_id(settings.published_dir) == release_id
    summary: dict[str, Any] = {
        "release_id": release_id,
        "published_at": manifest.get("published_at"),
        "active": active,
        "files": len(manifest.get("files", [])),
        "source": manifest.get("source"),
        "validation": manifest.get("validation"),
    }
    if manifest.get("previous_active") is not None:
        summary["previous_active"] = manifest["previous_active"]
    if settings is not None and release_id:
        summary["manifest"] = str(
            settings.published_dir / "releases" / release_id / "release.json"
        )
    return summary


def _run_summary(record: dict[str, Any]) -> dict[str, Any]:
    result = record.get("result")
    release_id = None
    if isinstance(result, dict) and isinstance(result.get("release"), dict):
        release_id = result["release"].get("release_id")
    return {
        "run_id": record.get("run_id"),
        "kind": record.get("kind"),
        "status": record.get("status"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "current_stage": record.get("current_stage"),
        "release_id": release_id,
        "error": record.get("error"),
        "stages": [
            {"name": stage.get("name"), "status": stage.get("status")}
            for stage in record.get("stages", [])
        ],
    }


def _command_init(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser().resolve()
    write_default_config(config_path)
    settings = load_settings(config_path)
    for directory in (
        settings.imagery_dir,
        settings.work_dir,
        settings.runs_dir,
        settings.published_dir / "releases",
        settings.published_dir / "active",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    print(
        json.dumps(
            {
                "config": str(config_path),
                "imagery": str(settings.imagery_dir),
                "work": str(settings.work_dir),
                "runs": str(settings.runs_dir),
                "published": str(settings.published_dir),
                "next": "Add a baseline flight with: minetiles archive-add --kind baseline ...",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _command_archive_add(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    settings.imagery_dir.mkdir(parents=True, exist_ok=True)
    with FileLock(lock_path(settings), settings.lock_timeout_seconds):
        flight = catalog.add_flight(
            settings.imagery_dir,
            args.images,
            flight_id=args.flight,
            kind=args.kind,
            captured_at=args.captured_at,
            region_file=args.region,
        )
    print(json.dumps(flight.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _command_flights(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    print(
        json.dumps(
            [flight.to_dict() for flight in catalog.list_flights(settings.imagery_dir)],
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _command_plan(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    included, excluded = catalog.select_effective_images(settings.imagery_dir)
    payload = {
        "included_count": len(included),
        "excluded_count": len(excluded),
        "included": [
            {
                "flight_id": image.flight.id,
                "source": image.relative_path,
                "lon": image.position.lon if image.position else None,
                "lat": image.position.lat if image.position else None,
            }
            for image in included
        ],
        "excluded": [
            {
                "flight_id": image.flight.id,
                "source": image.relative_path,
                "superseded_by": image.superseded_by,
            }
            for image in excluded
        ],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _command_build(args: argparse.Namespace, runner: RunnerLike | None) -> int:
    settings = load_settings(args.config)
    outcome = run_catalog_build(
        settings,
        publish=not args.no_publish,
        label=args.label,
        extra_args=tuple(args.arg),
        runner=runner,
    )
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0


def _command_reconstruct(args: argparse.Namespace, runner: RunnerLike | None) -> int:
    settings = load_settings(args.config)
    outcome = run_standalone_reconstruction(
        settings,
        args.images,
        publish=args.publish,
        label=args.label,
        extra_args=tuple(args.arg),
        runner=runner,
    )
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0


def _command_publish(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    source_manifest = None
    if args.source_manifest is not None:
        try:
            source_manifest = json.loads(
                Path(args.source_manifest).expanduser().read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Cannot read source manifest {args.source_manifest}: {exc}") from exc
        if not isinstance(source_manifest, dict):
            raise ConfigError("--source-manifest must contain a JSON object")
    with FileLock(lock_path(settings), settings.lock_timeout_seconds):
        manifest = publish_release(
            args.tileset,
            settings.published_dir,
            label=args.label,
            source_manifest=source_manifest,
        )
    print(json.dumps(_release_summary(manifest, settings), ensure_ascii=False, indent=2))
    return 0


def _command_validate(args: argparse.Namespace) -> int:
    boundary = args.boundary if args.boundary is not None else args.tileset.parent
    report = validate_tileset(args.tileset, boundary=boundary)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _command_list(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    manifests = list_releases(settings.published_dir)
    print(
        json.dumps(
            [_release_summary(manifest, settings) for manifest in manifests],
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _command_rollback(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    with FileLock(lock_path(settings), settings.lock_timeout_seconds):
        manifest = rollback_release(settings.published_dir, target=args.to)
    print(json.dumps(_release_summary(manifest, settings), ensure_ascii=False, indent=2))
    return 0


def _command_prune(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    with FileLock(lock_path(settings), settings.lock_timeout_seconds):
        result = prune_releases(settings.published_dir, args.keep)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _command_verify(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    with FileLock(lock_path(settings), settings.lock_timeout_seconds):
        release_id = args.release or active_release_id(settings.published_dir)
        if not release_id:
            raise ConfigError("No active release; specify a release id to verify")
        manifest = verify_release(settings.published_dir, release_id, verify_hashes=True)
    summary = _release_summary(manifest, settings)
    summary["active"] = release_id == active_release_id(settings.published_dir)
    summary["verified"] = True
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _command_status(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    if args.run:
        record = load_run(settings.runs_dir, args.run)
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    records = list_runs(settings.runs_dir, limit=args.limit)
    payload = {
        "active_release": active_release_id(settings.published_dir),
        "runs": [_run_summary(record) for record in records],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _command_logs(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    text = read_stage_log(settings.runs_dir, args.run_id, args.stage)
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="minetiles",
        description="Versioned full-mine photogrammetry and 3D Tiles publishing",
    )
    parser.add_argument(
        "--config",
        default="minetiles.toml",
        help="TOML config path (default: minetiles.toml)",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="Create config and runtime directories")

    archive = sub.add_parser(
        "archive-add", parents=[common], help="Permanently archive a flight's raw images"
    )
    archive.add_argument("--images", type=Path, required=True, help="Directory of raw images")
    archive.add_argument("--flight", required=True, help="Unique flight id")
    archive.add_argument("--kind", choices=["baseline", "update"], required=True)
    archive.add_argument(
        "--captured-at",
        default=None,
        help="ISO-8601 capture time (updates must be newer than earlier flights)",
    )
    archive.add_argument(
        "--region",
        type=Path,
        default=None,
        help="GeoJSON WGS84 polygon covered by an update flight",
    )

    sub.add_parser("flights", parents=[common], help="List archived flights")

    sub.add_parser(
        "plan",
        parents=[common],
        help="Show which archived images are effective for the next full-mine rebuild",
    )

    build = sub.add_parser(
        "build",
        parents=[common],
        help="Reconstruct the full mine from effective archived imagery and publish",
    )
    build.add_argument("--no-publish", action="store_true", help="Validate build without publishing")
    build.add_argument("--label", default=None, help="Explicit release id")
    build.add_argument(
        "--arg",
        action="append",
        default=[],
        help="Extra ODM argument; repeat for each token, for example --arg=--fast-orthophoto",
    )

    reconstruct = sub.add_parser(
        "reconstruct",
        parents=[common],
        help="Run a standalone ODM reconstruction from one image directory",
    )
    reconstruct.add_argument("--images", type=Path, required=True)
    reconstruct.add_argument("--publish", action="store_true", help="Publish after validation")
    reconstruct.add_argument("--label", default=None)
    reconstruct.add_argument("--arg", action="append", default=[])

    publish = sub.add_parser(
        "publish", parents=[common], help="Validate, seal, and activate an existing tileset"
    )
    publish.add_argument("--tileset", type=Path, required=True)
    publish.add_argument("--label", default=None)
    publish.add_argument(
        "--source-manifest",
        type=Path,
        default=None,
        help="Optional JSON provenance object to store inside the release",
    )

    validate = sub.add_parser("validate", parents=[common], help="Validate a B3DM tileset tree")
    validate.add_argument("--tileset", type=Path, required=True)
    validate.add_argument(
        "--boundary",
        type=Path,
        default=None,
        help="Permitted content root (default: tileset directory)",
    )

    sub.add_parser("list", parents=[common], help="List published releases")

    rollback = sub.add_parser(
        "rollback", parents=[common], help="Atomically reactivate a previous release"
    )
    rollback.add_argument("--to", default=None, help="Release id (default: previous release)")

    prune = sub.add_parser(
        "prune", parents=[common], help="Remove old inactive releases while retaining rollback"
    )
    prune.add_argument("--keep", type=int, required=True, help="Number of newest releases to keep")

    verify = sub.add_parser(
        "verify", parents=[common], help="Verify release checksums, file set, and tileset"
    )
    verify.add_argument("release", nargs="?", default=None, help="Release id (default: active)")

    status = sub.add_parser("status", parents=[common], help="Show build/publish task status")
    status.add_argument("--run", default=None, help="Show one run record in full")
    status.add_argument("--limit", type=int, default=20)

    logs = sub.add_parser("logs", parents=[common], help="Print a stage log for a run")
    logs.add_argument("run_id")
    logs.add_argument("--stage", default="odm")

    return parser


def main(argv: list[str] | None = None, *, runner: RunnerLike | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            return _command_init(args)
        if args.command == "archive-add":
            return _command_archive_add(args)
        if args.command == "flights":
            return _command_flights(args)
        if args.command == "plan":
            return _command_plan(args)
        if args.command == "build":
            return _command_build(args, runner)
        if args.command == "reconstruct":
            return _command_reconstruct(args, runner)
        if args.command == "publish":
            return _command_publish(args)
        if args.command == "validate":
            return _command_validate(args)
        if args.command == "list":
            return _command_list(args)
        if args.command == "rollback":
            return _command_rollback(args)
        if args.command == "prune":
            return _command_prune(args)
        if args.command == "verify":
            return _command_verify(args)
        if args.command == "status":
            return _command_status(args)
        if args.command == "logs":
            return _command_logs(args)
        raise ConfigError(f"Unknown command: {args.command}")
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    except (MineTilesError, FileNotFoundError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

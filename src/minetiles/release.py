"""Immutable release publishing, verification, atomic activation, and rollback."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

from .errors import PublishError, ValidationError
from .fsutil import read_json, utc_now_iso, utc_timestamp_compact, write_json_atomic
from .tileset import rewrite_root_tileset_uris, validate_tileset

RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RELEASE_SEQUENCE_RE = re.compile(r"^v(\d+)(?:-|$)")
_METADATA_FILE = "release.json"


def releases_root(published_dir: Path) -> Path:
    return Path(published_dir) / "releases"


def active_dir(published_dir: Path) -> Path:
    return Path(published_dir) / "active"


def state_path(published_dir: Path) -> Path:
    return Path(published_dir) / "state.json"


def release_dir(published_dir: Path, release_id: str) -> Path:
    validate_release_id(release_id)
    return releases_root(published_dir) / release_id


def validate_release_id(release_id: str) -> str:
    if not isinstance(release_id, str) or not RELEASE_ID_RE.fullmatch(release_id):
        raise PublishError(
            "Release id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63} (no slashes)"
        )
    return release_id


def next_release_id(releases_dir: Path) -> str:
    """Return the next monotonic vNNN-<UTC timestamp> release id.

    Any directory named vNNN or vNNN-... counts toward the sequence (so an
    interrupted or manually named v001-test cannot be reused), while unrelated
    directories are ignored.
    """
    root = Path(releases_dir)
    max_number = 0
    if root.is_dir():
        for child in root.iterdir():
            if not child.is_dir():
                continue
            match = _RELEASE_SEQUENCE_RE.match(child.name)
            if match:
                max_number = max(max_number, int(match.group(1)))
    timestamp = utc_timestamp_compact()
    while True:
        candidate = f"v{max_number + 1:03d}-{timestamp}"
        if not (root / candidate).exists():
            return candidate
        # Two publications within the same second must still get distinct ids.
        max_number += 1


def _inside(path: Path, boundary: Path) -> bool:
    try:
        path.relative_to(boundary)
        return True
    except ValueError:
        return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_records(
    root: Path, *, exclude: set[str] | None = None, hash_files: bool = True
) -> list[dict[str, Any]]:
    excluded = exclude or set()
    records: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        if path.is_symlink():
            raise PublishError(f"Release content may not be a symlink: {relative}")
        record: dict[str, Any] = {"path": relative, "size": path.stat().st_size}
        if hash_files:
            record["sha256"] = _sha256(path)
        records.append(record)
    return records


def _release_id_from_active_entry(published_dir: Path) -> str | None:
    """Infer the served release from active/tileset.json's rewritten URIs.

    The tileset entry is what Nginx actually serves, so it is authoritative if a
    crash ever leaves active/release.json or state.json one step behind.
    """
    entry = active_dir(published_dir) / "tileset.json"
    if not entry.is_file():
        return None
    try:
        data = json.loads(entry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ids: set[str] = set()

    def visit(tile: Any) -> None:
        if not isinstance(tile, dict):
            return
        content = tile.get("content")
        uris: list[Any] = []
        if isinstance(content, dict):
            uris.extend([content.get("uri"), content.get("url")])
        uris.append(tile.get("url"))
        for uri in uris:
            if not isinstance(uri, str) or not uri.startswith("../releases/"):
                continue
            remainder = uri[len("../releases/") :]
            release_id = remainder.split("/", 1)[0]
            if RELEASE_ID_RE.fullmatch(release_id):
                ids.add(release_id)
        for child in tile.get("children", []) or []:
            visit(child)

    visit(data.get("root") if isinstance(data, dict) else None)
    if len(ids) == 1:
        return next(iter(ids))
    return None


def _read_active_release_id(published_dir: Path) -> str | None:
    from_entry = _release_id_from_active_entry(published_dir)
    if from_entry is not None:
        return from_entry
    info = active_dir(published_dir) / _METADATA_FILE
    if not info.is_file():
        return None
    try:
        data = read_json(info)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("release_id"), str):
        release_id = data["release_id"]
        if RELEASE_ID_RE.fullmatch(release_id):
            return release_id
    return None


def _read_state(published_dir: Path) -> dict[str, Any]:
    path = state_path(published_dir)
    if not path.is_file():
        return {"schema_version": 1, "active": None, "previous": None, "history": []}
    try:
        data = read_json(path)
    except (OSError, ValueError) as exc:
        raise PublishError(f"Cannot read publish state {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise PublishError(f"Unsupported publish state format: {path}")
    data.setdefault("active", None)
    data.setdefault("previous", None)
    data.setdefault("history", [])
    return data


def read_state(published_dir: Path) -> dict[str, Any]:
    """Return state with ``active`` reconciled against active/release.json."""
    state = _read_state(published_dir)
    active_from_entry = _read_active_release_id(published_dir)
    if active_from_entry is not None:
        state["active"] = active_from_entry
    return state


def active_release_id(published_dir: Path) -> str | None:
    return read_state(published_dir).get("active")


def load_release_manifest(release_directory: Path) -> dict[str, Any]:
    path = Path(release_directory) / _METADATA_FILE
    if not path.is_file():
        raise PublishError(f"Release metadata not found: {path}")
    try:
        manifest = read_json(path)
    except (OSError, ValueError) as exc:
        raise PublishError(f"Cannot read release metadata {path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise PublishError(f"Unsupported release metadata format: {path}")
    if not isinstance(manifest.get("files"), list):
        raise PublishError(f"Release metadata has no file manifest: {path}")
    return manifest


def verify_release(
    published_dir: Path, release_id: str, *, verify_hashes: bool = True
) -> dict[str, Any]:
    """Verify a stored release's manifest, exact file set, hashes, and tileset."""
    directory = release_dir(published_dir, release_id).resolve()
    root = releases_root(published_dir).resolve()
    if not _inside(directory, root) or not directory.is_dir():
        raise PublishError(f"Release not found: {release_id}")
    manifest = load_release_manifest(directory)
    if manifest.get("release_id") != release_id:
        raise PublishError(
            f"Release id mismatch in {directory / _METADATA_FILE}: "
            f"{manifest.get('release_id')!r} != {release_id!r}"
        )
    if manifest.get("tileset") != "tileset.json":
        raise PublishError(f"Release {release_id} manifest does not point at tileset.json")

    listed: dict[str, dict[str, Any]] = {}
    for record in manifest["files"]:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            raise PublishError(f"Malformed file record in release {release_id}")
        relative = record["path"]
        pure = Path(relative)
        candidate = (directory / pure).resolve()
        if pure.is_absolute() or ".." in pure.parts or not _inside(candidate, directory):
            raise PublishError(f"Release manifest path escapes release: {relative!r}")
        if relative in listed:
            raise PublishError(f"Duplicate release manifest path: {relative!r}")
        listed[relative] = record

    actual = _file_records(directory, exclude={_METADATA_FILE}, hash_files=verify_hashes)
    actual_paths = {record["path"] for record in actual}
    missing = sorted(set(listed) - actual_paths)
    unlisted = sorted(actual_paths - set(listed))
    if missing:
        raise PublishError(f"Release {release_id} is missing files: {', '.join(missing[:5])}")
    if unlisted:
        raise PublishError(f"Release {release_id} has unlisted files: {', '.join(unlisted[:5])}")
    if verify_hashes:
        for record in actual:
            expected = listed[record["path"]]
            if expected.get("size") != record["size"] or expected.get("sha256") != record["sha256"]:
                raise PublishError(
                    f"Checksum mismatch in release {release_id}: {record['path']}"
                )
    else:
        for record in actual:
            expected = listed[record["path"]]
            if expected.get("size") != record["size"]:
                raise PublishError(
                    f"File size mismatch in release {release_id}: {record['path']}"
                )
    try:
        validate_tileset(directory / "tileset.json", boundary=directory)
    except ValidationError as exc:
        raise PublishError(f"Release {release_id} failed tileset validation: {exc}") from exc
    return manifest


def _write_active_metadata(published_dir: Path, manifest: dict[str, Any]) -> None:
    info = {
        "release_id": manifest["release_id"],
        "published_at": manifest.get("published_at"),
        "tileset": "tileset.json",
        "release_manifest": f"../releases/{manifest['release_id']}/{_METADATA_FILE}",
    }
    write_json_atomic(active_dir(published_dir) / _METADATA_FILE, info)


def activate_release(
    published_dir: Path,
    release_id: str,
    *,
    action: str = "activate",
    verify_hashes: bool = False,
) -> dict[str, Any]:
    """Atomically point active/tileset.json at an existing immutable release.

    The root tileset document is rewritten so all of its URIs resolve to
    ``../releases/<id>/...``. The new document is validated from a sibling
    preflight directory before the active entry is atomically replaced.
    """
    published_dir = Path(published_dir)
    validate_release_id(release_id)
    if verify_hashes:
        manifest = verify_release(published_dir, release_id, verify_hashes=True)
    else:
        manifest = verify_release(published_dir, release_id, verify_hashes=False)

    directory = release_dir(published_dir, release_id)
    try:
        root_data = json.loads((directory / "tileset.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishError(f"Cannot read tileset for release {release_id}: {exc}") from exc
    rewritten = rewrite_root_tileset_uris(root_data, release_id)

    published_dir.mkdir(parents=True, exist_ok=True)
    preflight = published_dir / f".activate-{secrets.token_hex(4)}"
    preflight.mkdir(parents=False, exist_ok=False)
    try:
        write_json_atomic(preflight / "tileset.json", rewritten)
        try:
            validate_tileset(preflight / "tileset.json", boundary=published_dir.resolve())
        except ValidationError as exc:
            raise PublishError(
                f"Active entry rewritten for release {release_id} failed validation: {exc}"
            ) from exc
    finally:
        shutil.rmtree(preflight, ignore_errors=True)

    active = active_dir(published_dir)
    active.mkdir(parents=True, exist_ok=True)
    entry = active / "tileset.json"
    prior = _read_active_release_id(published_dir) or _read_state(published_dir).get("active")
    previous_bytes = entry.read_bytes() if entry.is_file() else None
    write_json_atomic(entry, rewritten)
    try:
        validate_tileset(entry, boundary=published_dir.resolve())
    except ValidationError as exc:
        if previous_bytes is None:
            entry.unlink(missing_ok=True)
        else:
            write_json_atomic(entry, json.loads(previous_bytes.decode("utf-8")))
        raise PublishError(f"Switched active entry failed validation: {exc}") from exc

    _write_active_metadata(published_dir, manifest)

    state = _read_state(published_dir)
    if prior and prior != release_id:
        state["previous"] = prior
    state["active"] = release_id
    state["updated_at"] = utc_now_iso()
    history = state.setdefault("history", [])
    history.append(
        {
            "action": action,
            "to": release_id,
            "from": prior if prior != release_id else None,
            "at": state["updated_at"],
        }
    )
    state["history"] = history[-100:]
    write_json_atomic(state_path(published_dir), state)
    return manifest


def publish_release(
    tileset: Path,
    published_dir: Path,
    label: str | None = None,
    source_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, copy, checksum, seal, and activate a new immutable release.

    Any failure before activation removes the staging directory and leaves the
    active entry untouched. ``release.json`` is written only after every tile is
    stored, and the sealed directory is renamed into ``releases/`` before the
    active pointer is atomically replaced.
    """
    tileset = Path(tileset)
    published_dir = Path(published_dir)
    source_root = tileset.parent.resolve()
    published_resolved = published_dir.resolve()
    releases = releases_root(published_dir)

    if not tileset.is_file():
        raise PublishError(f"tileset.json not found: {tileset}")
    if _inside(source_root, published_resolved) or _inside(published_resolved, source_root):
        raise PublishError(
            "Source tileset directory and the managed published directory must not contain "
            "each other"
        )

    try:
        source_validation = validate_tileset(tileset, boundary=source_root)
    except ValidationError as exc:
        raise PublishError(f"Source tileset failed validation: {exc}") from exc

    release_id = validate_release_id(label) if label else next_release_id(releases)
    releases.mkdir(parents=True, exist_ok=True)
    destination = releases / release_id
    if destination.exists():
        raise PublishError(f"Release already exists: {release_id}")

    staging = releases / f".staging-{release_id}-{secrets.token_hex(4)}"
    try:
        shutil.copytree(source_root, staging, symlinks=False)
        copied_metadata = staging / _METADATA_FILE
        if copied_metadata.exists():
            copied_metadata.unlink()

        source_record: dict[str, Any] | None = None
        if source_manifest is not None:
            provenance = staging / "provenance" / "source-manifest.json"
            write_json_atomic(provenance, source_manifest)
            source_record = {
                "kind": source_manifest.get("kind", "unknown"),
                "manifest": "provenance/source-manifest.json",
            }

        try:
            validation = validate_tileset(staging / "tileset.json", boundary=staging)
        except ValidationError as exc:
            raise PublishError(f"Copied tileset failed validation: {exc}") from exc

        files = _file_records(staging, exclude={_METADATA_FILE})
        manifest = {
            "schema_version": 1,
            "release_id": release_id,
            "published_at": utc_now_iso(),
            "tileset": "tileset.json",
            "source": source_record,
            "validation": validation,
            "source_validation": source_validation,
            "files": files,
        }
        write_json_atomic(staging / _METADATA_FILE, manifest)
        if destination.exists():
            raise PublishError(f"Release already exists: {release_id}")
        os.rename(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    manifest = activate_release(published_dir, release_id, action="publish", verify_hashes=False)
    return manifest


def rollback_release(
    published_dir: Path, target: str | None = None, *, verify_hashes: bool = True
) -> dict[str, Any]:
    """Reactivate a previously published release after verifying its integrity."""
    published_dir = Path(published_dir)
    state = read_state(published_dir)
    current = state.get("active")
    target_id = target or state.get("previous")
    if not target_id:
        raise PublishError("No previous release is recorded; specify --to RELEASE")
    validate_release_id(target_id)
    if target_id == current:
        raise PublishError(f"Release {target_id} is already active")
    manifest = activate_release(
        published_dir, target_id, action="rollback", verify_hashes=verify_hashes
    )
    result = dict(manifest)
    result["previous_active"] = current
    return result


def list_releases(published_dir: Path) -> list[dict[str, Any]]:
    root = releases_root(published_dir)
    if not root.is_dir():
        return []
    active = active_release_id(published_dir)
    releases: list[dict[str, Any]] = []
    for directory in root.iterdir():
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        metadata = directory / _METADATA_FILE
        if not metadata.is_file():
            continue
        try:
            manifest = load_release_manifest(directory)
        except PublishError:
            continue
        item = dict(manifest)
        item["active"] = manifest.get("release_id") == active
        releases.append(item)
    releases.sort(key=lambda item: (str(item.get("published_at") or ""), str(item.get("release_id"))), reverse=True)
    return releases


def prune_releases(published_dir: Path, keep: int) -> dict[str, Any]:
    """Delete old inactive releases outside the newest ``keep`` entries.

    The active release and the recorded previous release (used by bare rollback)
    are always protected, even if that means keeping more than ``keep``.
    """
    if not isinstance(keep, int) or keep < 1:
        raise PublishError("--keep must be an integer >= 1")
    published_dir = Path(published_dir)
    releases = list_releases(published_dir)
    state = read_state(published_dir)
    protected: set[str] = set()
    for index, manifest in enumerate(releases):
        release_id = manifest.get("release_id")
        if not isinstance(release_id, str):
            continue
        if index < keep or manifest.get("active") or release_id in {state.get("active"), state.get("previous")}:
            protected.add(release_id)
    removed: list[str] = []
    for manifest in releases:
        release_id = manifest.get("release_id")
        if not isinstance(release_id, str) or release_id in protected:
            continue
        directory = releases_root(published_dir) / release_id
        if not _inside(directory.resolve(), releases_root(published_dir).resolve()):
            continue
        shutil.rmtree(directory)
        removed.append(release_id)
    return {"kept": sorted(protected), "removed": removed}

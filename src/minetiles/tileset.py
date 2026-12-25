"""Validation and active-index rewriting for B3DM 3D Tiles."""

from __future__ import annotations

import copy
import json
import math
import struct
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import ValidationError
from .fsutil import utc_now_iso

_B3DM_HEADER = struct.Struct("<4s6I")  # 28 bytes
_GLB_HEADER = struct.Struct("<4sII")
_GLB_CHUNK_HEADER = struct.Struct("<I4s")


def _inside(path: Path, boundary: Path) -> bool:
    try:
        path.relative_to(boundary)
        return True
    except ValueError:
        return False


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _require_numbers(values: Any, count: int, context: str) -> None:
    if not isinstance(values, list) or len(values) != count:
        raise ValidationError(f"{context} must be an array of {count} finite numbers")
    if not all(_is_number(item) for item in values):
        raise ValidationError(f"{context} must contain only finite numbers")


def _validate_glb_stream(
    handle,
    offset: int,
    length: int,
    path: Path,
    *,
    allow_b3dm_padding: bool = False,
) -> None:
    """Validate a GLB 2.0 payload without loading the binary chunk into memory.

    A B3DM payload may end with up to seven zero bytes of alignment padding after
    the GLB declared by its header (the B3DM tile itself is 8-byte aligned).
    Standalone GLB files must match their declared byteLength exactly.
    """
    if length < _GLB_HEADER.size:
        raise ValidationError(f"GLB payload is shorter than its 12-byte header: {path}")
    handle.seek(offset)
    header = handle.read(_GLB_HEADER.size)
    if len(header) != _GLB_HEADER.size:
        raise ValidationError(f"Cannot read GLB header in {path}")
    magic, version, declared_length = _GLB_HEADER.unpack(header)
    if magic != b"glTF" or version != 2:
        raise ValidationError(f"Invalid GLB 2.0 header in {path}")
    slack = length - declared_length
    if slack < 0 or (slack > 0 and (not allow_b3dm_padding or slack > 7)):
        raise ValidationError(
            f"GLB byteLength mismatch in {path}: header={declared_length}, region={length}"
        )
    if declared_length < _GLB_HEADER.size + _GLB_CHUNK_HEADER.size:
        raise ValidationError(f"GLB payload has no JSON chunk: {path}")
    chunk_header = handle.read(_GLB_CHUNK_HEADER.size)
    if len(chunk_header) != _GLB_CHUNK_HEADER.size:
        raise ValidationError(f"Cannot read GLB JSON chunk header in {path}")
    chunk_length, chunk_type = _GLB_CHUNK_HEADER.unpack(chunk_header)
    if chunk_type != b"JSON":
        raise ValidationError(f"First GLB chunk is not JSON in {path}")
    if chunk_length == 0 or chunk_length % 4 != 0:
        raise ValidationError(f"GLB JSON chunk length is invalid in {path}: {chunk_length}")
    if _GLB_HEADER.size + _GLB_CHUNK_HEADER.size + chunk_length > declared_length:
        raise ValidationError(f"GLB JSON chunk exceeds file length in {path}")
    if slack:
        handle.seek(offset + declared_length)
        padding = handle.read(slack)
        if len(padding) != slack or padding != b"\x00" * slack:
            raise ValidationError(
                f"GLB byteLength mismatch in {path}: header={declared_length}, "
                f"region={length} (non-zero trailing padding)"
            )


def validate_b3dm_file(path: Path) -> int:
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            header = handle.read(_B3DM_HEADER.size)
            if len(header) < _B3DM_HEADER.size:
                raise ValidationError(f"B3DM file is shorter than its 28-byte header: {path}")
            (
                magic,
                version,
                declared_length,
                feature_json,
                feature_bin,
                batch_json,
                batch_bin,
            ) = _B3DM_HEADER.unpack(header)
            if magic != b"b3dm":
                raise ValidationError(f"Invalid B3DM magic in {path}")
            if version != 1:
                raise ValidationError(f"Unsupported B3DM version {version} in {path}")
            if declared_length != size:
                raise ValidationError(
                    f"B3DM byteLength mismatch in {path}: header={declared_length}, actual={size}"
                )
            payload_start = _B3DM_HEADER.size + feature_json + feature_bin + batch_json + batch_bin
            if payload_start > size:
                raise ValidationError(f"B3DM table lengths exceed file length in {path}")
            payload_length = size - payload_start
            if payload_length == 0:
                raise ValidationError(f"B3DM tile contains no GLB payload: {path}")
            _validate_glb_stream(
                handle, payload_start, payload_length, path, allow_b3dm_padding=True
            )
    except OSError as exc:
        raise ValidationError(f"Cannot read B3DM tile {path}: {exc}") from exc
    return size


def validate_glb_file(path: Path) -> int:
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            _validate_glb_stream(handle, 0, size, path)
    except OSError as exc:
        raise ValidationError(f"Cannot read GLB tile {path}: {exc}") from exc
    return size


def _validate_bounding_volume(volume: Any, context: str) -> None:
    if not isinstance(volume, dict):
        raise ValidationError(f"{context} is missing a boundingVolume object")
    if "box" in volume:
        _require_numbers(volume["box"], 12, f"{context} boundingVolume.box")
    elif "region" in volume:
        _require_numbers(volume["region"], 6, f"{context} boundingVolume.region")
    elif "sphere" in volume:
        _require_numbers(volume["sphere"], 4, f"{context} boundingVolume.sphere")
        if volume["sphere"][3] < 0:
            raise ValidationError(f"{context} boundingVolume.sphere radius cannot be negative")
    else:
        raise ValidationError(f"{context} boundingVolume needs box, region, or sphere")


def validate_tileset(tileset_path: Path, boundary: Path | None = None) -> dict[str, Any]:
    """Validate a B3DM 3D Tiles tree and its relative references.

    The entry file must be named ``tileset.json``. Every referenced local content
    URI must resolve to an existing file inside ``boundary`` (default: the entry's
    folder). External tilesets are followed recursively and cycles are rejected.
    B3DM headers and their embedded GLB payloads are checked. Implicit tiling is
    rejected because the active entry rewriting only supports explicit trees and
    external tileset documents.
    """
    tileset_path = Path(tileset_path)
    if tileset_path.name != "tileset.json":
        raise ValidationError(f"Main tileset file must be named tileset.json: {tileset_path}")
    if not tileset_path.is_file():
        raise ValidationError(f"tileset.json not found: {tileset_path}")
    tileset_path = tileset_path.resolve()
    boundary = (Path(boundary) if boundary is not None else tileset_path.parent).resolve()
    if not _inside(tileset_path, boundary):
        raise ValidationError(f"Tileset {tileset_path} is outside permitted root {boundary}")

    stats: dict[str, Any] = {
        "tileset_count": 0,
        "tile_count": 0,
        "max_depth": 0,
        "content_references": 0,
        "content_count": 0,
        "external_tileset_references": 0,
        "b3dm_count": 0,
        "b3dm_bytes": 0,
        "glb_count": 0,
        "glb_bytes": 0,
        "other_content_count": 0,
        "other_content_bytes": 0,
    }
    seen_tilesets: set[Path] = set()
    active_stack: set[Path] = set()
    seen_content: set[Path] = set()

    def validate_document(owner: Path, data: Any, *, is_root: bool) -> str:
        if not isinstance(data, dict):
            raise ValidationError(f"Tileset JSON root must be an object: {owner}")
        asset = data.get("asset")
        version = asset.get("version") if isinstance(asset, dict) else None
        if version not in {"1.0", "1.1"}:
            raise ValidationError(f"Tileset {owner} has unsupported asset.version: {version!r}")
        if "root" not in data:
            raise ValidationError(f"Tileset {owner} has no root tile")
        walk_tile(data["root"], owner, 0, is_root=is_root)
        return version

    def load_external(path: Path) -> None:
        path = path.resolve()
        if not _inside(path, boundary):
            raise ValidationError(f"External tileset escapes permitted root: {path}")
        if path in active_stack:
            raise ValidationError(f"Cyclic external tileset reference: {path}")
        if path in seen_tilesets:
            return
        if not path.is_file():
            raise ValidationError(f"External tileset not found: {path}")
        active_stack.add(path)
        try:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValidationError(f"Invalid tileset JSON {path}: {exc}") from exc
            validate_document(path, data, is_root=False)
            seen_tilesets.add(path)
            stats["tileset_count"] += 1
        finally:
            active_stack.discard(path)

    def validate_content(uri: Any, owner: Path, context: str) -> None:
        if not isinstance(uri, str) or not uri.strip():
            raise ValidationError(f"{context} in {owner} has an empty or non-string URI")
        if "\\" in uri:
            raise ValidationError(f"{context} URI must use forward slashes: {uri!r}")
        parsed = urlsplit(uri)
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
            raise ValidationError(f"{context} URI must be a local relative file path: {uri!r}")
        if uri.startswith("/"):
            raise ValidationError(f"{context} URI must be relative: {uri!r}")
        relative = unquote(parsed.path)
        if not relative:
            raise ValidationError(f"{context} has an empty path in {owner}")
        target = (owner.parent / relative).resolve()
        if not _inside(target, boundary):
            raise ValidationError(f"{context} resolves outside permitted root: {uri!r}")
        if not target.is_file():
            raise ValidationError(f"{context} target not found: {uri!r} -> {target}")
        stats["content_references"] += 1
        suffix = target.suffix.lower()
        if suffix == ".json":
            stats["external_tileset_references"] += 1
            load_external(target)
            return
        if suffix not in {".b3dm", ".glb", ".gltf", ".pnts", ".i3dm", ".cmpt"}:
            raise ValidationError(f"Unsupported tile content type: {target.name} ({uri!r})")
        if target in seen_content:
            return
        seen_content.add(target)
        stats["content_count"] += 1
        if suffix == ".b3dm":
            size = validate_b3dm_file(target)
            stats["b3dm_count"] += 1
            stats["b3dm_bytes"] += size
        elif suffix == ".glb":
            size = validate_glb_file(target)
            stats["glb_count"] += 1
            stats["glb_bytes"] += size
        else:
            size = target.stat().st_size
            stats["other_content_count"] += 1
            stats["other_content_bytes"] += size

    def walk_tile(tile: Any, owner: Path, depth: int, *, is_root: bool) -> None:
        if not isinstance(tile, dict):
            raise ValidationError(f"Tile must be an object in {owner}")
        if "implicitTiling" in tile:
            raise ValidationError(
                f"Tile in {owner} uses implicitTiling, which MineTiles does not publish"
            )
        stats["tile_count"] += 1
        stats["max_depth"] = max(stats["max_depth"], depth)
        context = f"Tile in {owner}"
        _validate_bounding_volume(tile.get("boundingVolume"), context)
        if "content" in tile:
            content = tile["content"]
            if not isinstance(content, dict):
                raise ValidationError(f"Tile content must be an object in {owner}")
            if "boundingVolume" in content:
                _validate_bounding_volume(content["boundingVolume"], f"{context} content")
            uri = content.get("uri", content.get("url"))
            validate_content(uri, owner, "Tile content")
        elif "url" in tile:
            validate_content(tile["url"], owner, "Legacy tile url")

        geometric_error = tile.get("geometricError")
        if geometric_error is not None:
            if not _is_number(geometric_error) or geometric_error < 0:
                raise ValidationError(f"{context} geometricError must be a non-negative number")
        elif is_root or depth > 0:
            raise ValidationError(f"{context} is missing geometricError")
        if "transform" in tile:
            _require_numbers(tile["transform"], 16, f"{context} transform")

        children = tile.get("children", [])
        if not isinstance(children, list):
            raise ValidationError(f"Tile children must be an array in {owner}")
        for child in children:
            walk_tile(child, owner, depth + 1, is_root=False)

    active_stack.add(tileset_path)
    try:
        try:
            root_data = json.loads(tileset_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Invalid root tileset JSON {tileset_path}: {exc}") from exc
        asset_version = validate_document(tileset_path, root_data, is_root=True)
        seen_tilesets.add(tileset_path)
        stats["tileset_count"] += 1
    finally:
        active_stack.discard(tileset_path)

    if stats["b3dm_count"] == 0:
        raise ValidationError(
            "No B3DM tile content found; this pipeline publishes B3DM tilesets (GLB-only is rejected)"
        )

    return {
        "valid": True,
        "asset_version": asset_version,
        **stats,
        "checked_at": utc_now_iso(),
    }


def rewrite_root_tileset_uris(root_data: dict[str, Any], release_id: str) -> dict[str, Any]:
    """Return a copy whose root-document URIs point at ``releases/<release_id>/``.

    ``active/tileset.json`` lives one directory below the published root, so
    prefixing every root content URI with ``../releases/<id>/`` pins a viewer that
    loaded the active entry to that immutable release, even if ``active`` is
    switched while the viewer is still fetching descendants.
    """
    prefix = f"../releases/{release_id}/"
    rewritten = copy.deepcopy(root_data)

    def visit(tile: Any) -> None:
        if not isinstance(tile, dict):
            return
        content = tile.get("content")
        if isinstance(content, dict):
            if isinstance(content.get("uri"), str):
                content["uri"] = prefix + content["uri"]
            if isinstance(content.get("url"), str):
                content["url"] = prefix + content["url"]
        elif isinstance(tile.get("url"), str):
            tile["url"] = prefix + tile["url"]
        for child in tile.get("children", []) or []:
            visit(child)

    visit(rewritten.get("root"))
    return rewritten

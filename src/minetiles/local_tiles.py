"""Write a georeferenced terrain surface as tiled, textured B3DM 3D Tiles.

The local launcher produces one regular ENU height grid and one north-up
photo-textured atlas. This module splits that surface into spatial tiles,
packages each tile as an embedded-texture GLB inside a B3DM wrapper, and writes
a tileset.json whose root transform places the local ENU frame on the WGS84
ellipsoid.
"""

from __future__ import annotations

import io
import json
import math
import struct
import time
from pathlib import Path
from typing import Any


def _make_glb(positions_enu, uvs, indices, texture_jpeg: bytes) -> bytes:
    """Build a self-contained glTF 2.0 binary with an unlit textured mesh."""
    import numpy as np

    pos = np.asarray(positions_enu, dtype=np.float64)
    # glTF is Y-up: (east, up, -north). 3D Tiles applies the Y-up to Z-up
    # conversion, yielding (east, north, up) in the tile's ENU frame.
    gltf_pos = np.stack([pos[:, 0], pos[:, 2], -pos[:, 1]], axis=1).astype("<f4")
    uv = np.asarray(uvs, dtype=np.float64).astype("<f4")
    raw_indices = np.asarray(indices).reshape(-1)
    if len(pos) <= 65535:
        index_array = raw_indices.astype("<u2")
        index_component = 5123
    else:
        index_array = raw_indices.astype("<u4")
        index_component = 5125

    def pad4(data: bytes) -> bytes:
        return data + b"\x00" * ((-len(data)) % 4)

    chunks: list[bytes] = []
    views: list[dict[str, Any]] = []
    offset = 0

    def add_view(data: bytes, target: int | None = None) -> int:
        nonlocal offset
        view: dict[str, Any] = {
            "buffer": 0,
            "byteOffset": offset,
            "byteLength": len(data),
        }
        if target is not None:
            view["target"] = target
        chunks.append(pad4(data))
        offset += len(chunks[-1])
        views.append(view)
        return len(views) - 1

    add_view(gltf_pos.tobytes(), 34962)
    add_view(uv.tobytes(), 34962)
    add_view(index_array.tobytes(), 34963)
    image_view = add_view(texture_jpeg)
    binary_buffer = b"".join(chunks)

    accessors = [
        {
            "bufferView": 0,
            "componentType": 5126,
            "count": int(len(pos)),
            "type": "VEC3",
            "min": [float(value) for value in gltf_pos.min(axis=0)],
            "max": [float(value) for value in gltf_pos.max(axis=0)],
        },
        {
            "bufferView": 1,
            "componentType": 5126,
            "count": int(len(uv)),
            "type": "VEC2",
        },
        {
            "bufferView": 2,
            "componentType": index_component,
            "count": int(len(index_array)),
            "type": "SCALAR",
        },
    ]
    document = {
        "asset": {"version": "2.0", "generator": "MineTiles local ODM-compatible launcher"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [
            {
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "TEXCOORD_0": 1},
                        "indices": 2,
                        "material": 0,
                        "mode": 4,
                    }
                ]
            }
        ],
        "materials": [
            {
                "pbrMetallicRoughness": {
                    "baseColorTexture": {"index": 0},
                    "metallicFactor": 0.0,
                    "roughnessFactor": 1.0,
                },
                "extensions": {"KHR_materials_unlit": {}},
                "doubleSided": True,
            }
        ],
        "textures": [{"sampler": 0, "source": 0}],
        "images": [{"bufferView": image_view, "mimeType": "image/jpeg"}],
        "samplers": [
            {"magFilter": 9729, "minFilter": 9987, "wrapS": 33071, "wrapT": 33071}
        ],
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary_buffer)}],
        "extensionsUsed": ["KHR_materials_unlit"],
    }
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_chunk = json_bytes + b" " * ((-len(json_bytes)) % 4)
    binary_padded = binary_buffer + b"\x00" * ((-len(binary_buffer)) % 4)
    total = 12 + 8 + len(json_chunk) + 8 + len(binary_padded)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<I4s", len(json_chunk), b"JSON")
        + json_chunk
        + struct.pack("<I4s", len(binary_padded), b"BIN\x00")
        + binary_padded
    )


def make_b3dm(glb: bytes) -> bytes:
    """Wrap a GLB in a B3DM v1 container aligned to 8 bytes."""
    feature_table = b'{"BATCH_LENGTH":0}'
    feature_table += b" " * ((-len(feature_table)) % 8)
    body_length = 28 + len(feature_table) + len(glb)
    total_length = body_length + ((-body_length) % 8)
    header = struct.pack(
        "<4s6I",
        b"b3dm",
        1,
        total_length,
        len(feature_table),
        0,
        0,
        0,
    )
    return header + feature_table + glb + b"\x00" * (total_length - body_length)


def ecef_transform(lat0: float, lon0: float) -> list[float]:
    """Column-major 4x4 matrix mapping local ENU to ECEF at (lat0, lon0)."""
    import numpy as np
    from pyproj import Transformer

    transformer = Transformer.from_crs("EPSG:4326", "EPSG:4978", always_xy=True)
    ecef0 = np.array(transformer.transform(lon0, lat0, 0.0), dtype=np.float64)
    lat = math.radians(lat0)
    lon = math.radians(lon0)
    east = np.array([-math.sin(lon), math.cos(lon), 0.0])
    north = np.array(
        [-math.sin(lat) * math.cos(lon), -math.sin(lat) * math.sin(lon), math.cos(lat)]
    )
    up = np.array([math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat)])
    matrix = np.eye(4)
    matrix[:3, 0] = east
    matrix[:3, 1] = north
    matrix[:3, 2] = up
    matrix[:3, 3] = ecef0
    # 3D Tiles matrices are column-major.
    return [float(matrix[row, col]) for col in range(4) for row in range(4)]


def _output_grid_spans(coord, tile_size: float) -> list[tuple[int, int]]:
    import numpy as np

    step = float(np.median(np.diff(coord))) if len(coord) > 1 else tile_size
    cell_count = len(coord) - 1
    cells_per_tile = max(1, int(math.ceil(tile_size / step)))
    return [
        (start, min(cell_count, start + cells_per_tile))
        for start in range(0, cell_count, cells_per_tile)
    ]


def write_b3dm_tileset(
    surface: dict[str, Any],
    out_dir: str | Path,
    *,
    tile_size: float = 256.0,
    erosion_m: float = 1.5,
    jpeg_quality: int = 88,
    generator: str = "MineTiles local ODM-compatible launcher",
) -> dict[str, Any]:
    """Split a composed ENU surface into B3DM tiles under ``out_dir``.

    ``surface`` keys:
      - ``xs``, ``ys``: 1-D height-grid coordinates (metres, ENU)
      - ``zz``: 2-D heights with shape ``(len(ys), len(xs))``
      - ``tx``: texture pixel size in metres
      - ``tex_ox``, ``tex_oy``: lower-left origin of texture pixel edges
      - ``tex``: ``(ny, nx, 3)`` uint8, row 0 = south
      - ``cov``: ``(ny, nx)`` boolean texture coverage
      - ``anchor``: ``(lat0, lon0)`` for the ENU frame
    """
    import numpy as np
    from PIL import Image
    from scipy.ndimage import binary_erosion, label

    started = time.time()
    out_dir = Path(out_dir)
    tiles_dir = out_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    for stale in tiles_dir.glob("*.b3dm"):
        stale.unlink()

    xs = np.asarray(surface["xs"], dtype=np.float64)
    ys = np.asarray(surface["ys"], dtype=np.float64)
    zz = np.asarray(surface["zz"], dtype=np.float64)
    tx = float(surface["tx"])
    tex_ox = float(surface["tex_ox"])
    tex_oy = float(surface["tex_oy"])
    tex = np.asarray(surface["tex"], dtype=np.uint8)
    cov = np.asarray(surface["cov"], dtype=bool)
    lat0, lon0 = (float(value) for value in surface["anchor"])

    ny, nx = cov.shape
    if tex.shape[:2] != (ny, nx):
        raise ValueError("Texture and coverage arrays must have matching shapes")

    # Remove tiny disconnected fragments, then trim the noisy outer rim so
    # triangles only reference sound, photo-covered texels.
    labels, component_count = label(cov)
    if component_count > 1:
        counts = np.bincount(labels.ravel())
        counts[0] = 0
        cov = labels == int(counts.argmax())
    erode_iterations = max(1, int(round(erosion_m / tx))) if erosion_m > 0 else 0
    mask = (
        binary_erosion(cov, iterations=erode_iterations, border_value=0)
        if erode_iterations
        else cov.copy()
    )
    if not mask.any():
        raise ValueError("Surface coverage became empty after trimming")

    def mask_at_nodes(x_coord, y_coord) -> np.ndarray:
        col = np.floor((x_coord - tex_ox) / tx).astype(np.int64)
        row = np.floor((y_coord - tex_oy) / tx).astype(np.int64)
        inside_range = (
            (col >= 0) & (col < nx) & (row >= 0) & (row < ny)
        )
        valid = np.zeros(x_coord.shape, dtype=bool)
        valid[inside_range] = mask[row[inside_range], col[inside_range]]
        return valid

    # Height nodes are in the same order as the mesh grid (row = y index).
    grid_x, grid_y = np.meshgrid(xs, ys)
    node_mask = mask_at_nodes(grid_x, grid_y)
    cell_ok = (
        node_mask[:-1, :-1]
        & node_mask[1:, :-1]
        & node_mask[:-1, 1:]
        & node_mask[1:, 1:]
    )
    if not cell_ok.any():
        raise ValueError("No valid terrain cells remain for tiling")

    # North-up atlas for tile crops (row 0 = north).
    tex_north = tex[::-1, :, :]
    oy_top = tex_oy + ny * tx
    x_spans = _output_grid_spans(xs, tile_size)
    y_spans = _output_grid_spans(ys, tile_size)

    children: list[dict[str, Any]] = []
    used_any = np.zeros(node_mask.shape, dtype=bool)
    total_bytes = 0
    for j0, j1 in y_spans:
        for i0, i1 in x_spans:
            cell_sub = cell_ok[j0:j1, i0:i1]
            if not cell_sub.any():
                continue
            used = np.zeros((j1 - j0 + 1, i1 - i0 + 1), dtype=bool)
            used[:-1, :-1] |= cell_sub
            used[1:, :-1] |= cell_sub
            used[:-1, 1:] |= cell_sub
            used[1:, 1:] |= cell_sub
            jj, ii = np.nonzero(used)
            node_indices = np.full(used.shape, -1, dtype=np.int32)
            node_indices[jj, ii] = np.arange(len(jj))

            vx = xs[i0 + ii]
            vy = ys[j0 + jj]
            vz = zz[j0 + jj, i0 + ii]
            positions = np.stack([vx, vy, vz], axis=1)

            xl, xr = xs[i0], xs[i1]
            yb, yt = ys[j0], ys[j1]
            c0 = max(0, int(math.floor((xl - tex_ox) / tx)))
            c1 = min(nx, int(math.ceil((xr - tex_ox) / tx)))
            r0 = max(0, int(math.floor((oy_top - yt) / tx)))
            r1 = min(ny, int(math.ceil((oy_top - yb) / tx)))
            if c1 <= c0 or r1 <= r0:
                continue
            crop = tex_north[r0:r1, c0:c1, :]
            xc0 = tex_ox + c0 * tx
            yc_top = oy_top - r0 * tx
            u = (vx - xc0) / ((c1 - c0) * tx)
            v = (yc_top - vy) / ((r1 - r0) * tx)
            uvs = np.stack([u, v], axis=1)

            cj, ci = np.nonzero(cell_sub)
            v00 = node_indices[cj, ci]
            v10 = node_indices[cj, ci + 1]
            v01 = node_indices[cj + 1, ci]
            v11 = node_indices[cj + 1, ci + 1]
            indices = np.stack(
                [v00, v10, v11, v00, v11, v01], axis=1
            ).reshape(-1)

            buffer = io.BytesIO()
            Image.fromarray(crop).save(
                buffer, format="JPEG", quality=jpeg_quality, optimize=True
            )
            glb = _make_glb(positions, uvs, indices, buffer.getvalue())
            b3dm = make_b3dm(glb)
            name = f"tile_{j0}_{i0}.b3dm"
            (tiles_dir / name).write_bytes(b3dm)
            total_bytes += len(b3dm)

            used_any[j0 : j1 + 1, i0 : i1 + 1] |= used
            minimum = positions.min(axis=0)
            maximum = positions.max(axis=0)
            center = (minimum + maximum) / 2.0
            half = np.maximum((maximum - minimum) / 2.0, 0.1)
            children.append(
                {
                    "boundingVolume": {
                        "box": [
                            float(center[0]),
                            float(center[1]),
                            float(center[2]),
                            float(half[0]),
                            0,
                            0,
                            0,
                            float(half[1]),
                            0,
                            0,
                            0,
                            float(half[2]),
                        ]
                    },
                    "geometricError": 0.0,
                    "refine": "REPLACE",
                    "content": {"uri": f"tiles/{name}"},
                }
            )

    if not children:
        raise ValueError("No tile content was generated")

    used_j, used_i = np.nonzero(used_any)
    px = xs[used_i]
    py = ys[used_j]
    pz = zz[used_j, used_i]
    minimum = np.array([px.min(), py.min(), pz.min()])
    maximum = np.array([px.max(), py.max(), pz.max()])
    center = (minimum + maximum) / 2.0
    half = np.maximum((maximum - minimum) / 2.0, 1.0)
    root = {
        "boundingVolume": {
            "box": [
                float(center[0]),
                float(center[1]),
                float(center[2]),
                float(half[0]),
                0,
                0,
                0,
                float(half[1]),
                0,
                0,
                0,
                float(half[2]),
            ]
        },
        "geometricError": max(20.0, float(min(half[0], half[1]) / 2.0)),
        "refine": "REPLACE",
        "transform": ecef_transform(lat0, lon0),
        "children": children,
    }
    tileset = {
        "asset": {"version": "1.0", "generator": generator},
        "geometricError": max(100.0, float(max(half[0], half[1]))),
        "root": root,
    }
    (out_dir / "tileset.json").write_text(
        json.dumps(tileset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "tileset": str(out_dir / "tileset.json"),
        "tile_count": len(children),
        "b3dm_bytes": total_bytes,
        "valid_cells": int(cell_ok.sum()),
        "total_cells": int(cell_ok.size),
        "duration_seconds": round(time.time() - started, 3),
    }

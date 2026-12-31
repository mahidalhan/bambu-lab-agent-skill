#!/usr/bin/env python3
"""Inspect and sanitize an STL mesh using Python's standard library only.

Features:
- Parses both binary and ASCII STL files cleanly.
- Checks mesh watertightness (open edges and non-manifold edges) and signed volume.
- Reports exact millimeter dimensions (extents_mm) so an agent can read them back
  to the operator before slicing.
- Unless --check is set, centers X/Y at 0, drops min Z to 0, snaps vertices to a
  power-of-two float32 grid, drops collapsed slivers, recomputes unit face normals,
  and writes a clean binary STL.

Usage:
  python3 scripts/prep_stl.py input.stl --check
  python3 scripts/prep_stl.py input.stl output.stl
  python3 scripts/prep_stl.py input.stl output.stl --strict
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, List, Tuple

Vec3 = Tuple[float, float, float]
Tri = Tuple[Vec3, Vec3, Vec3]

BINARY_HEADER_SIZE = 84
BINARY_TRI_SIZE = 50
GRIDS = (1.0 / 1024.0, 1.0 / 4096.0, 1.0 / 16384.0, 1.0 / 65536.0)


def read_stl(path: Path) -> Tuple[List[Tri], str]:
    raw = path.read_bytes()
    if len(raw) >= BINARY_HEADER_SIZE:
        count = struct.unpack_from("<I", raw, 80)[0]
        if BINARY_HEADER_SIZE + count * BINARY_TRI_SIZE == len(raw):
            tris: List[Tri] = []
            offset = BINARY_HEADER_SIZE
            for _ in range(count):
                _, _, _, x1, y1, z1, x2, y2, z2, x3, y3, z3, _ = struct.unpack_from(
                    "<12fH", raw, offset
                )
                tris.append(((x1, y1, z1), (x2, y2, z2), (x3, y3, z3)))
                offset += BINARY_TRI_SIZE
            return tris, "binary"

    text = raw.decode("utf-8", errors="replace")
    verts: List[Vec3] = []
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 4 and parts[0].lower() == "vertex":
            try:
                verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
            except ValueError as exc:
                raise ValueError(f"Malformed ASCII STL vertex line: {line!r}") from exc
    if not verts or len(verts) % 3 != 0:
        raise ValueError("File is neither a valid binary STL nor a valid ASCII STL")
    tris = [(verts[i], verts[i + 1], verts[i + 2]) for i in range(0, len(verts), 3)]
    return tris, "ascii"


def quantize_vertex(v: Vec3, scale: float = 1e5) -> Tuple[int, int, int]:
    return (round(v[0] * scale), round(v[1] * scale), round(v[2] * scale))


def analyze_topology(tris: Iterable[Tri]) -> Tuple[bool, int, int, float]:
    directed: Counter[Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = Counter()
    undirected: Counter[Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = Counter()
    signed_vol6 = 0.0

    for a, b, c in tris:
        signed_vol6 += (
            a[0] * (b[1] * c[2] - b[2] * c[1])
            - a[1] * (b[0] * c[2] - b[2] * c[0])
            + a[2] * (b[0] * c[1] - b[1] * c[0])
        )
        qa, qb, qc = quantize_vertex(a), quantize_vertex(b), quantize_vertex(c)
        if qa == qb or qb == qc or qa == qc:
            continue
        for u, v in ((qa, qb), (qb, qc), (qc, qa)):
            directed[(u, v)] += 1
            edge = (u, v) if u < v else (v, u)
            undirected[edge] += 1

    open_edges = 0
    non_manifold_edges = 0
    for (u, v), count in undirected.items():
        if count == 1:
            open_edges += 1
        elif count > 2:
            non_manifold_edges += 1
        elif directed[(u, v)] != 1 or directed[(v, u)] != 1:
            non_manifold_edges += 1

    watertight = bool(undirected) and open_edges == 0 and non_manifold_edges == 0
    volume_mm3 = signed_vol6 / 6.0
    return watertight, open_edges, non_manifold_edges, volume_mm3


def bounds(tris: Iterable[Tri]) -> Tuple[Vec3, Vec3]:
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    for tri in tris:
        for x, y, z in tri:
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
            if z < min_z:
                min_z = z
            if z > max_z:
                max_z = z
    return (min_x, min_y, min_z), (max_x, max_y, max_z)


def snap_and_clean(tris: List[Tri]) -> Tuple[List[Tri], int, float]:
    lo, hi = bounds(tris)
    cx = lo[0] + (hi[0] - lo[0]) / 2.0
    cy = lo[1] + (hi[1] - lo[1]) / 2.0
    z0 = lo[2]

    shifted: List[Tri] = [
        (
            (a[0] - cx, a[1] - cy, a[2] - z0),
            (b[0] - cx, b[1] - cy, b[2] - z0),
            (c[0] - cx, c[1] - cy, c[2] - z0),
        )
        for a, b, c in tris
    ]

    best_tris: List[Tri] = []
    best_dropped = len(shifted) + 1
    best_grid = GRIDS[0]

    for grid in GRIDS:
        inv = 1.0 / grid
        kept: List[Tri] = []
        dropped = 0
        for a, b, c in shifted:
            sa = (
                struct.unpack("<f", struct.pack("<f", round(a[0] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(a[1] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(a[2] * inv) * grid))[0],
            )
            sb = (
                struct.unpack("<f", struct.pack("<f", round(b[0] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(b[1] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(b[2] * inv) * grid))[0],
            )
            sc = (
                struct.unpack("<f", struct.pack("<f", round(c[0] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(c[1] * inv) * grid))[0],
                struct.unpack("<f", struct.pack("<f", round(c[2] * inv) * grid))[0],
            )
            if sa == sb or sb == sc or sa == sc:
                dropped += 1
            else:
                kept.append((sa, sb, sc))
        best_tris, best_dropped, best_grid = kept, dropped, grid
        if dropped == 0:
            break

    if best_tris:
        min_z = min(v[2] for tri in best_tris for v in tri)
        if min_z != 0.0:
            best_tris = [
                (
                    (a[0], a[1], a[2] - min_z),
                    (b[0], b[1], b[2] - min_z),
                    (c[0], c[1], c[2] - min_z),
                )
                for a, b, c in best_tris
            ]
    return best_tris, best_dropped, best_grid


def face_normal(a: Vec3, b: Vec3, c: Vec3) -> Vec3:
    ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag > 0.0:
        return (nx / mag, ny / mag, nz / mag)
    return (0.0, 0.0, 0.0)


def write_binary_stl(path: Path, tris: List[Tri]) -> None:
    header = b"Cleaned by bambu-lab-agent-skill prep_stl.py".ljust(80, b"\0")[:80]
    chunks = [header, struct.pack("<I", len(tris))]
    pack = struct.Struct("<12fH").pack
    for a, b, c in tris:
        nx, ny, nz = face_normal(a, b, c)
        chunks.append(pack(nx, ny, nz, a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2], 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(chunks))


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and sanitize STL files for headless Bambu slicing.")
    parser.add_argument("input", type=Path, help="Input STL file (binary or ASCII).")
    parser.add_argument("output", type=Path, nargs="?", help="Output cleaned binary STL file.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only inspection mode (do not write an output STL).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if mesh is not watertight or has inverted normals.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output JSON (default; accepted for CLI consistency).",
    )
    args = parser.parse_args(argv)

    if not args.check and args.output is None:
        parser.error("Provide an output STL path or pass --check for read-only inspection.")

    tris, fmt = read_stl(args.input)
    if not tris:
        raise ValueError("STL contains zero triangles")

    watertight, open_edges, non_manifold_edges, vol_mm3 = analyze_topology(tris)

    if args.check:
        lo, hi = bounds(tris)
        report = {
            "input": str(args.input),
            "format_in": fmt,
            "triangles": len(tris),
            "extents_mm": [round(hi[i] - lo[i], 2) for i in range(3)],
            "bounds_mm": {
                "min": [round(v, 3) for v in lo],
                "max": [round(v, 3) for v in hi],
            },
            "watertight_input": watertight,
            "open_edges": open_edges,
            "non_manifold_edges": non_manifold_edges,
            "volume_cm3": round(abs(vol_mm3) / 1000.0, 3) if watertight else None,
            "inverted_normals": bool(watertight and vol_mm3 < 0),
        }
    else:
        cleaned, dropped, grid = snap_and_clean(tris)
        if not cleaned:
            raise ValueError("All triangles collapsed during snapping; mesh may be degenerate")
        write_binary_stl(args.output, cleaned)
        lo, hi = bounds(cleaned)
        report = {
            "input": str(args.input),
            "output": str(args.output),
            "format_in": fmt,
            "triangles_in": len(tris),
            "triangles_out": len(cleaned),
            "dropped_slivers": dropped,
            "grid_mm": grid,
            "extents_mm": [round(hi[i] - lo[i], 2) for i in range(3)],
            "bounds_mm": {
                "min": [round(v, 3) for v in lo],
                "max": [round(v, 3) for v in hi],
            },
            "watertight_input": watertight,
            "open_edges": open_edges,
            "non_manifold_edges": non_manifold_edges,
            "volume_cm3": round(abs(vol_mm3) / 1000.0, 3) if watertight else None,
            "inverted_normals": bool(watertight and vol_mm3 < 0),
        }

    print(json.dumps(report, indent=2))
    if args.strict and (not watertight or report.get("inverted_normals")):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": "Verify the input is a valid binary or ASCII STL exported in millimeters.",
                },
                indent=2,
            )
        )
        sys.exit(1)

#!/usr/bin/env python3
"""Verify, scrub, and summarize a Project .3mf for external 3D print-farm handoff.

Why Project .3mf instead of raw .stl:
  Raw .stl files drop orientation, bed placement, layer height, wall loops,
  infill, supports, seam placement, and filament/bed settings. A Project .3mf
  locks all of those so a 3D print farm opens the exact intended build plate.

Standard library only. Zero network or GUI access.

Exit codes:
  0 = Project .3mf verified (and scrubbed cleanly if --scrub was passed)
  1 = Verification failed (or warnings present with --strict)
  2 = CLI usage error

Usage:
  python3 scripts/farm_3mf.py project.3mf
  python3 scripts/farm_3mf.py project.3mf --scrub --out clean-farm.3mf
  python3 scripts/farm_3mf.py plate.gcode.3mf --allow-sliced
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS = {"m": NS_CORE, "p": NS_PROD}

SCRUB_MODEL_METADATA = {
    "Designer",
    "DesignerUserId",
    "DesignerCover",
    "ProfileUserId",
    "ProfileCover",
    "Copyright",
    "Origin",
    "CreationDate",
    "ModificationDate",
}

PATH_LEAK_RE = re.compile(
    r"(?:/Users/[^\"'<>\s]+|/home/[^\"'<>\s]+|/var/folders/[^\"'<>\s]+|"
    r"[A-Za-z]:\\Users\\[^\"'<>\s]+|[A-Za-z]:/Users/[^\"'<>\s]+)"
)
IP_LEAK_RE = re.compile(
    r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|100\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
)
SERIAL_LEAK_RE = re.compile(r"\b(?:03919|01P00|00M09|094[0-9A-Z])[A-Za-z0-9]{8,14}\b")


def _first_scalar(val: Any) -> Any:
    if isinstance(val, list):
        return val[0] if val else None
    return val


def _parse_matrix(text: Optional[str]) -> List[List[float]]:
    if not text or not text.strip():
        return [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
    vals = [float(x) for x in text.split()]
    if len(vals) != 12:
        raise ValueError(f"Invalid 3MF transform matrix (expected 12 floats, got {len(vals)})")
    # 3MF spec stores column-major 3x3 linear part followed by translation tx, ty, tz
    return [
        [vals[0], vals[3], vals[6], vals[9]],
        [vals[1], vals[4], vals[7], vals[10]],
        [vals[2], vals[5], vals[8], vals[11]],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _mat_mul(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
    out = [[0.0] * 4 for _ in range(4)]
    for i in range(4):
        for j in range(4):
            out[i][j] = sum(a[i][k] * b[k][j] for k in range(4))
    return out


def _mat_det3(m: List[List[float]]) -> float:
    return (
        m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
        - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
        + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
    )


def _apply_mat(m: List[List[float]], x: float, y: float, z: float) -> Tuple[float, float, float]:
    return (
        m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3],
        m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3],
        m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3],
    )


def _extract_mesh(obj_elem: ET.Element) -> Tuple[List[Tuple[float, float, float]], int]:
    mesh = obj_elem.find("m:mesh", NS)
    if mesh is None:
        return [], 0
    verts: List[Tuple[float, float, float]] = []
    for v in mesh.findall("m:vertices/m:vertex", NS):
        verts.append((float(v.get("x", "0")), float(v.get("y", "0")), float(v.get("z", "0"))))
    tri_count = len(mesh.findall("m:triangles/m:triangle", NS))
    return verts, tri_count


def _inspect_geometry(zf: zipfile.ZipFile) -> Dict[str, Any]:
    if "3D/3dmodel.model" not in zf.namelist():
        raise ValueError("Missing 3D/3dmodel.model inside .3mf archive")

    root = ET.fromstring(zf.read("3D/3dmodel.model"))
    unit = root.get("unit", "millimeter")
    objects_by_id = {obj.get("id"): obj for obj in root.findall("m:resources/m:object", NS)}
    part_cache: Dict[str, Dict[str, ET.Element]] = {}

    def get_external_object(part_path: str, oid: str) -> Optional[ET.Element]:
        clean = part_path.lstrip("/")
        if clean not in part_cache:
            if clean not in zf.namelist():
                raise ValueError(f"Referenced component mesh not found in archive: {clean}")
            part_root = ET.fromstring(zf.read(clean))
            part_cache[clean] = {o.get("id"): o for o in part_root.findall("m:resources/m:object", NS)}
        return part_cache[clean].get(oid)

    build_items = root.findall("m:build/m:item", NS)
    printable_items = [it for it in build_items if it.get("printable", "1") != "0"]

    min_xyz = [math.inf, math.inf, math.inf]
    max_xyz = [-math.inf, -math.inf, -math.inf]
    total_tris = 0
    mirrored = False

    def accumulate_object(obj_elem: ET.Element, xform: List[List[float]]) -> None:
        nonlocal total_tris, mirrored
        if _mat_det3(xform) < -1e-6:
            mirrored = True
        verts, tris = _extract_mesh(obj_elem)
        if verts and tris:
            total_tris += tris
            for vx, vy, vz in verts:
                wx, wy, wz = _apply_mat(xform, vx, vy, vz)
                if wx < min_xyz[0]:
                    min_xyz[0] = wx
                if wx > max_xyz[0]:
                    max_xyz[0] = wx
                if wy < min_xyz[1]:
                    min_xyz[1] = wy
                if wy > max_xyz[1]:
                    max_xyz[1] = wy
                if wz < min_xyz[2]:
                    min_xyz[2] = wz
                if wz > max_xyz[2]:
                    max_xyz[2] = wz
        for comp in obj_elem.findall("m:components/m:component", NS):
            c_mat = _mat_mul(xform, _parse_matrix(comp.get("transform")))
            ext_path = comp.get(f"{{{NS_PROD}}}path")
            c_oid = comp.get("objectid")
            if ext_path:
                target = get_external_object(ext_path, c_oid or "")
            else:
                target = objects_by_id.get(c_oid)
            if target is not None:
                accumulate_object(target, c_mat)

    for item in printable_items:
        obj = objects_by_id.get(item.get("objectid"))
        if obj is not None:
            accumulate_object(obj, _parse_matrix(item.get("transform")))

    extents = None
    min_z = None
    if total_tris > 0 and min_xyz[0] != math.inf:
        extents = [round(max_xyz[i] - min_xyz[i], 2) for i in range(3)]
        min_z = round(min_xyz[2], 3)

    return {
        "unit": unit,
        "part_count": len(printable_items),
        "triangles": total_tris,
        "extents_mm": extents,
        "min_z_mm": min_z,
        "mirrored_transform": mirrored,
    }


def _scan_leaks(zf: zipfile.ZipFile) -> List[str]:
    leaks: List[str] = []
    for name in sorted(zf.namelist()):
        if not name.endswith((".model", ".config", ".xml", ".json")):
            continue
        raw = zf.read(name).decode("utf-8", errors="replace")
        if name == "3D/3dmodel.model":
            try:
                root = ET.fromstring(raw)
                for md in root.findall("m:metadata", NS):
                    mname = md.get("name", "")
                    mval = (md.text or "").strip()
                    if mname in SCRUB_MODEL_METADATA and mval:
                        leaks.append(f"{name}: non-empty metadata {mname}={mval!r}")
            except ET.ParseError:
                pass
        if name == "Metadata/model_settings.config":
            try:
                mroot = ET.fromstring(raw)
                for md in mroot.findall(".//metadata[@key='source_file']"):
                    val = md.get("value", "")
                    if "/" in val or "\\" in val:
                        leaks.append(f"{name}: source_file contains local path ({val!r})")
            except ET.ParseError:
                pass
        for match in PATH_LEAK_RE.findall(raw):
            leaks.append(f"{name}: local filesystem path detected ({match!r})")
        for match in IP_LEAK_RE.findall(raw):
            leaks.append(f"{name}: private IP detected ({match!r})")
        for match in SERIAL_LEAK_RE.findall(raw):
            leaks.append(f"{name}: printer serial pattern detected ({match!r})")
    return sorted(set(leaks))


def scrub_3mf(src: Path, dst: Path, *, strip_gcode: bool = False) -> str:
    """Write a vendor-safe copy of src with personal metadata and local paths scrubbed."""
    if src.resolve() == dst.resolve():
        raise ValueError("--out must be a different path from the input .3mf")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dst.with_suffix(dst.suffix + ".tmp")

    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            name = info.filename
            if strip_gcode and re.fullmatch(r"Metadata/plate_\d+\.gcode(\.md5)?", name):
                continue
            data = zin.read(name)
            if name == "3D/3dmodel.model":
                text = data.decode("utf-8", errors="replace")
                for tag_name in SCRUB_MODEL_METADATA:
                    text = re.sub(
                        rf'(<metadata\s+name="{re.escape(tag_name)}"[^>]*>)(.*?)(</metadata>)',
                        r"\1\3",
                        text,
                        flags=re.S,
                    )
                data = text.encode("utf-8")
            elif name == "Metadata/model_settings.config":
                text = data.decode("utf-8", errors="replace")

                def _clean_source(match: re.Match) -> str:
                    val = match.group(2)
                    base = val.replace("\\", "/").rsplit("/", 1)[-1]
                    return f'{match.group(1)}{base}{match.group(3)}'

                text = re.sub(r'(key="source_file"\s+value=")([^"]*)(")', _clean_source, text)
                data = text.encode("utf-8")
            zout.writestr(info, data)

    tmp_out.replace(dst)
    return hashlib.sha256(dst.read_bytes()).hexdigest()


def _format_handoff_summary(filename: str, sha256: str, geom: Dict[str, Any], settings: Dict[str, Any], kind: str) -> str:
    ext = geom.get("extents_mm")
    dims = f"{ext[0]} x {ext[1]} x {ext[2]} mm" if ext else "unknown"
    sup_on = str(settings.get("enable_support") or "0") in ("1", "true", "True")
    sup_desc = f"ON ({settings.get('support_type') or 'auto'})" if sup_on else "OFF (0 supports)"
    lines = [
        f"3D Print-Farm Handoff Spec — {filename}",
        f"Package type: {'Project .3mf (unsliced, orientation + settings locked)' if kind == 'project_3mf' else 'Sliced .gcode.3mf (machine-locked)'}",
        f"SHA-256: {sha256}",
        f"Parts: {geom.get('part_count')} | Triangles: {geom.get('triangles')} | Bounding box: {dims}",
        f"Reference printer / nozzle: {settings.get('printer_model') or 'unspecified'} / {settings.get('nozzle_diameter') or '?'} mm",
        f"Material / bed plate: {settings.get('filament_type') or 'unspecified'} / {settings.get('curr_bed_type') or 'unspecified'}",
        f"Layer height: {settings.get('layer_height') or '?'} mm | Wall loops: {settings.get('wall_loops') or '?'} | Infill: {settings.get('sparse_infill_density') or '?'} ({settings.get('sparse_infill_pattern') or '?'})",
        f"Supports: {sup_desc} | Seam: {settings.get('seam_position') or 'default'} | Brim: {settings.get('brim_type') or 'default'} ({settings.get('brim_width') or '0'} mm, gap {settings.get('brim_object_gap') or '0'} mm)",
        "Vendor check before printing: confirm nozzle diameter, keep saved orientation untouched, and send back a slicer preview screenshot before hitting Print.",
    ]
    return "\n".join(lines)


def inspect_farm_3mf(path: Path, *, allow_sliced: bool = False) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []

    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        geom = _inspect_geometry(zf)
        gcode_files = sorted(n for n in names if re.fullmatch(r"Metadata/plate_\d+\.gcode", n))
        kind = "sliced_gcode_3mf" if gcode_files else "project_3mf"

        if gcode_files and not allow_sliced:
            errors.append(
                f"Embedded G-code found ({', '.join(gcode_files)}). External print farms need an unsliced Project .3mf "
                "(export with BambuStudio CLI omitting --slice, or re-run with --allow-sliced if farm explicitly wants machine-locked G-code)."
            )

        if geom["part_count"] <= 0 or geom["triangles"] <= 0:
            errors.append("No printable 3D mesh geometry found in 3D/3dmodel.model")
        if geom["unit"] != "millimeter":
            warnings.append(f"3MF unit is {geom['unit']!r} (expected 'millimeter')")
        if geom["mirrored_transform"]:
            errors.append("Negative-determinant (mirrored) transform matrix detected in 3D/3dmodel.model")
        if geom["min_z_mm"] is not None and abs(geom["min_z_mm"]) > 0.5:
            warnings.append(f"Mesh lowest point is Z={geom['min_z_mm']} mm (expected ~0.0 mm seated on build plate)")

        if "Metadata/model_settings.config" not in names:
            warnings.append("Missing Metadata/model_settings.config (part placement / extruder metadata)")

        raw_settings: Dict[str, Any] = {}
        if "Metadata/project_settings.config" in names:
            try:
                raw_settings = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                errors.append("Metadata/project_settings.config is malformed JSON")
        else:
            errors.append(
                "Missing Metadata/project_settings.config — this .3mf has geometry only without embedded print settings."
            )

        leaks = _scan_leaks(zf)

    settings = {
        "printer_model": _first_scalar(raw_settings.get("printer_model")),
        "nozzle_diameter": _first_scalar(raw_settings.get("nozzle_diameter")),
        "filament_type": _first_scalar(raw_settings.get("filament_type")),
        "curr_bed_type": _first_scalar(raw_settings.get("curr_bed_type")),
        "layer_height": _first_scalar(raw_settings.get("layer_height")),
        "wall_loops": _first_scalar(raw_settings.get("wall_loops")),
        "sparse_infill_density": _first_scalar(raw_settings.get("sparse_infill_density")),
        "sparse_infill_pattern": _first_scalar(raw_settings.get("sparse_infill_pattern")),
        "enable_support": _first_scalar(raw_settings.get("enable_support")),
        "support_type": _first_scalar(raw_settings.get("support_type")),
        "seam_position": _first_scalar(raw_settings.get("seam_position")),
        "brim_type": _first_scalar(raw_settings.get("brim_type")),
        "brim_width": _first_scalar(raw_settings.get("brim_width")),
        "brim_object_gap": _first_scalar(raw_settings.get("brim_object_gap")),
        "elefant_foot_compensation": _first_scalar(raw_settings.get("elefant_foot_compensation")),
    }

    if raw_settings:
        if raw_settings.get("inherits"):
            warnings.append(
                f"project_settings.config has unresolved inherits={raw_settings['inherits']!r}; "
                "flatten presets with scripts/flatten_preset.py so settings are self-contained."
            )
        for req_key in ("layer_height", "wall_loops", "sparse_infill_density", "filament_type"):
            if not settings.get(req_key):
                warnings.append(f"Missing recommended print-farm setting: {req_key}")
        if str(settings.get("filament_type") or "").upper() == "PETG" and settings.get("curr_bed_type") == "Cool Plate":
            warnings.append("PETG paired with Cool Plate (Bambu Studio rejects PETG on Cool Plate; set curr_bed_type='Textured PEI Plate')")

    if leaks:
        warnings.append(f"Found {len(leaks)} local/personal metadata item(s); run with --scrub --out clean-farm.3mf before sharing externally.")

    hint = None
    if errors:
        hint = "Export an unsliced Project .3mf with BambuStudio CLI omitting --slice (see references/print-farm-handoff.md)."
    elif leaks:
        hint = f"Run: python3 scripts/farm_3mf.py {path} --scrub --out clean-farm.3mf"

    return {
        "file": str(path),
        "kind": kind,
        "sha256": sha256,
        "gcode_members": gcode_files,
        "geometry": geom,
        "settings": settings,
        "metadata_leaks": leaks,
        "warnings": warnings,
        "errors": errors,
        "passed": len(errors) == 0,
        "hint": hint,
        "handoff_summary": _format_handoff_summary(path.name, sha256, geom, settings, kind),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify, scrub, and generate a vendor handoff spec from a Project .3mf for external 3D print farms."
    )
    parser.add_argument("input_3mf", type=Path, help="Input .3mf file (Project .3mf recommended for print farms).")
    parser.add_argument(
        "--scrub",
        action="store_true",
        help="Write a scrubbed copy stripping personal metadata tags and local filesystem paths.",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output path for scrubbed .3mf (required with --scrub).")
    parser.add_argument(
        "--strip-gcode",
        action="store_true",
        help="With --scrub, also remove embedded Metadata/plate_*.gcode files to convert to an unsliced Project .3mf.",
    )
    parser.add_argument(
        "--allow-sliced",
        action="store_true",
        help="Allow embedded Metadata/plate_*.gcode (only if farm explicitly requested pre-sliced G-code).",
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any warnings are present in addition to errors.")
    parser.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency).")
    args = parser.parse_args(argv)

    if args.scrub and args.out is None:
        parser.error("--scrub requires --out <clean-farm.3mf>")
    if args.out is not None and not args.scrub:
        parser.error("--out is only used together with --scrub")

    target_path = args.input_3mf
    scrubbed_info = None
    if args.scrub:
        out_sha = scrub_3mf(args.input_3mf, args.out, strip_gcode=args.strip_gcode)
        scrubbed_info = {"out": str(args.out), "sha256": out_sha, "stripped_gcode": bool(args.strip_gcode)}
        target_path = args.out

    report = inspect_farm_3mf(target_path, allow_sliced=args.allow_sliced)
    if scrubbed_info is not None:
        report["source_file"] = str(args.input_3mf)
        report["scrubbed_output"] = scrubbed_info

    print(json.dumps(report, indent=2))
    if report["errors"]:
        return 1
    if args.strict and report["warnings"]:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, zipfile.BadZipFile, ET.ParseError) as exc:
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": str(exc),
                    "hint": "Check that the input is a valid Bambu Studio / OrcaSlicer Project .3mf (see references/print-farm-handoff.md).",
                },
                indent=2,
            )
        )
        sys.exit(1)

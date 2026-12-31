#!/usr/bin/env python3
"""Offline forensic auditor for Bambu Studio / OrcaSlicer .gcode.3mf packages.

Zero printer, GUI, or network access. Standard library only.

Checks:
- Embedded G-code MD5 integrity and uncompressed G-code size.
- Target printer_model and slice_info.config printer_model_id.
- Authoritative skip_objects IDs (slice_info.config identify_id) cross-checked
  against G-code object markers, flagging mismatches against plate_1.json bbox_objects[].id.
- Start G-code homing (G28), bed leveling (G29), bed/nozzle heating (M140/M190/M104/M109),
  and AMS commands (M620/T0) so dropped preset templates never cause cold air-printing.
- Real extrusion XYZ bounds, layer counts, feature breakdown, and Layer-1 per-object E.
- Hidden Bambu slicer traps:
  * Metadata/layer_config_ranges.xml on multi-part plates
  * brim_object_gap == 0 combined with elefant_foot_compensation > 0 (secret brim gap)
  * Single-wall hollow tree supports (tree_support_wall_count < 2)
  * Fast support speeds (> 80 mm/s)

Usage:
  python3 scripts/audit_3mf.py plate.gcode.3mf
  python3 scripts/audit_3mf.py plate.gcode.3mf --printer "Bambu Lab A1" --no-supports --strict
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List
from xml.etree import ElementTree as ET

ARG_RE = re.compile(r"([XYZEFIJKRS])([-+]?(?:\d+(?:\.\d*)?|\.\d+))")
OBJ_LABEL_RE = re.compile(r";\s*start printing object,\s*unique label id:\s*(\S+)")
OBJ_ALT_RE = re.compile(r";\s*printing object\s+.+?\s+id:(\S+)")
TOTAL_LAYERS_RE = re.compile(r";\s*total layer number:\s*(\d+)")
TEMP_S_RE = re.compile(r"\bS([-+]?(?:\d+(?:\.\d*)?|\.\d+))")


def _first_scalar(val: Any) -> Any:
    if isinstance(val, list):
        return val[0] if val else None
    return val


def _to_float(val: Any) -> float | None:
    val = _first_scalar(val)
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    f = _to_float(val)
    return int(f) if f is not None else None


def parse_gcode(text: str) -> Dict[str, Any]:
    pos = [0.0, 0.0, 0.0]
    e_pos = 0.0
    rel_e = True
    rel_xyz = False
    layer = 0
    role = "Custom"
    current_obj: str | None = None

    feature_moves: Counter[str] = Counter()
    layer1_e_by_obj: Dict[str, float] = defaultdict(float)
    gcode_obj_ids: List[str] = []
    gcode_obj_seen = set()

    min_xyz = [math.inf, math.inf, math.inf]
    max_xyz = [-math.inf, -math.inf, -math.inf]
    extrusion_moves = 0
    arcs = 0

    start_cmds: Dict[str, Any] = {
        "has_g28": False,
        "has_g29": False,
        "has_m620": False,
        "has_t0": False,
        "nozzle_temps_c": [],
        "bed_temps_c": [],
        "saw_inch_g20": False,
    }
    nozzle_set = set()
    bed_set = set()

    total_layer_header = None
    m_total = TOTAL_LAYERS_RE.search(text)
    if m_total:
        total_layer_header = int(m_total.group(1))

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            if line.startswith("; CHANGE_LAYER"):
                layer += 1
            elif line.startswith("; FEATURE: "):
                role = line[len("; FEATURE: ") :].strip()
            else:
                m_obj = OBJ_LABEL_RE.match(line) or OBJ_ALT_RE.match(line)
                if m_obj:
                    oid = m_obj.group(1)
                    current_obj = oid
                    if oid not in gcode_obj_seen:
                        gcode_obj_seen.add(oid)
                        gcode_obj_ids.append(oid)
                elif line.startswith("; stop printing object"):
                    current_obj = None
            continue

        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        cmd = code.split()[0]

        if cmd == "G28":
            start_cmds["has_g28"] = True
            continue
        if cmd == "G29":
            start_cmds["has_g29"] = True
            continue
        if cmd == "M620":
            start_cmds["has_m620"] = True
            continue
        if cmd == "T0":
            start_cmds["has_t0"] = True
            continue
        if cmd == "G20":
            start_cmds["saw_inch_g20"] = True
            continue
        if cmd in ("M104", "M109"):
            ms = TEMP_S_RE.search(code)
            if ms:
                t = float(ms.group(1))
                if t > 0:
                    nozzle_set.add(t)
            continue
        if cmd in ("M140", "M190"):
            ms = TEMP_S_RE.search(code)
            if ms:
                t = float(ms.group(1))
                if t > 0:
                    bed_set.add(t)
            continue
        if cmd in ("M82", "M83"):
            rel_e = cmd == "M83"
            continue
        if cmd in ("G90", "G91"):
            rel_xyz = cmd == "G91"
            continue

        if cmd not in ("G0", "G1", "G2", "G3", "G92"):
            continue

        args = {k: float(v) for k, v in ARG_RE.findall(code)}
        if cmd == "G92":
            if "E" in args:
                e_pos = args["E"]
            continue

        end = list(pos)
        for idx, axis in enumerate("XYZ"):
            if axis in args:
                end[idx] = args[axis] + (pos[idx] if rel_xyz else 0.0)

        if "E" in args:
            advance = args["E"] if rel_e else args["E"] - e_pos
            e_pos = e_pos + args["E"] if rel_e else args["E"]
        else:
            advance = 0.0

        if advance > 0.0 and layer > 0 and role != "Custom":
            moved_xy = math.hypot(end[0] - pos[0], end[1] - pos[1]) > 1e-6
            if moved_xy or cmd in ("G2", "G3"):
                extrusion_moves += 1
                if cmd in ("G2", "G3"):
                    arcs += 1
                feature_moves[role] += 1
                for pt in (pos, end):
                    for i in range(3):
                        if pt[i] < min_xyz[i]:
                            min_xyz[i] = pt[i]
                        if pt[i] > max_xyz[i]:
                            max_xyz[i] = pt[i]
                if layer == 1 and current_obj is not None:
                    layer1_e_by_obj[current_obj] += advance

        pos = end

    start_cmds["nozzle_temps_c"] = sorted(nozzle_set)
    start_cmds["bed_temps_c"] = sorted(bed_set)

    bounds = None
    extents = None
    if extrusion_moves > 0:
        bounds = {
            "min_mm": [round(v, 3) for v in min_xyz],
            "max_mm": [round(v, 3) for v in max_xyz],
        }
        extents = [round(max_xyz[i] - min_xyz[i], 2) for i in range(3)]

    return {
        "layers_counted": layer,
        "layers_header": total_layer_header,
        "extrusion_moves": extrusion_moves,
        "arc_moves": arcs,
        "feature_moves": dict(sorted(feature_moves.items())),
        "extrusion_bounds": bounds,
        "extrusion_extents_mm": extents,
        "gcode_object_ids": gcode_obj_ids,
        "layer1_e_by_object": {k: round(v, 3) for k, v in sorted(layer1_e_by_obj.items())},
        "start_gcode": start_cmds,
    }


def audit_3mf(
    path: Path,
    plate: int = 1,
    expected_printer: str | None = None,
    no_supports: bool = False,
    cold_bed: bool = False,
    max_gcode_mb: float = 85.0,
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []

    raw_archive = path.read_bytes()
    archive_sha256 = hashlib.sha256(raw_archive).hexdigest()

    gcode_member = f"Metadata/plate_{plate}.gcode"
    md5_member = f"Metadata/plate_{plate}.gcode.md5"
    plate_json_member = f"Metadata/plate_{plate}.json"

    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if gcode_member not in names:
            raise ValueError(f"Missing {gcode_member} in archive (unsliced .3mf?)")
        if "Metadata/slice_info.config" not in names:
            raise ValueError("Missing Metadata/slice_info.config in archive")

        gcode_bytes = zf.read(gcode_member)
        gcode_sha256 = hashlib.sha256(gcode_bytes).hexdigest()
        gcode_md5 = hashlib.md5(gcode_bytes).hexdigest()
        gcode_mb = round(len(gcode_bytes) / (1024 * 1024), 3)

        md5_matches = None
        if md5_member in names:
            expected_md5 = zf.read(md5_member).decode("utf-8", errors="replace").strip().lower()
            md5_matches = gcode_md5.lower() == expected_md5
            if not md5_matches:
                errors.append(f"Embedded {md5_member} mismatch: got {gcode_md5}, expected {expected_md5}")
        else:
            warnings.append(f"Archive has no {md5_member} digest file")

        if gcode_mb > max_gcode_mb:
            warnings.append(
                f"Uncompressed G-code is {gcode_mb:.1f} MB (> {max_gcode_mb:.0f} MB threshold for ESP32/SD stability)"
            )

        slice_root = ET.fromstring(zf.read("Metadata/slice_info.config"))
        meta_map = {
            m.get("key", ""): m.get("value", "")
            for m in slice_root.findall(".//metadata")
            if m.get("key")
        }
        printer_model_id = meta_map.get("printer_model_id", "")
        if not printer_model_id:
            warnings.append("Metadata/slice_info.config is missing printer_model_id (common headless CLI omission)")

        slice_objects = []
        slice_ids = []
        for obj in slice_root.findall(".//object"):
            oid = obj.get("identify_id") or ""
            oname = obj.get("name") or ""
            skipped = obj.get("skipped") == "true"
            slice_objects.append({"identify_id": oid, "name": oname, "skipped": skipped})
            slice_ids.append(oid)

        if not slice_ids or any(not oid for oid in slice_ids) or len(set(slice_ids)) != len(slice_ids):
            errors.append("slice_info.config object identify_id values are missing or non-unique")

        bbox_id_mismatch = False
        if plate_json_member in names:
            try:
                pdata = json.loads(zf.read(plate_json_member).decode("utf-8"))
                bbox_objects = pdata.get("bbox_objects") or []
                bbox_ids = [str(o.get("id")) for o in bbox_objects if o.get("id") is not None]
                if bbox_ids and set(bbox_ids) != set(slice_ids):
                    bbox_id_mismatch = True
                    warnings.append(
                        "plate_1.json bbox_objects[].id differs from slice_info.config identify_id; "
                        "ALWAYS use slice_info.config identify_id for skip_objects"
                    )
            except (json.JSONDecodeError, UnicodeDecodeError):
                warnings.append(f"Could not parse {plate_json_member}")

        settings: Dict[str, Any] = {}
        if "Metadata/project_settings.config" in names:
            try:
                settings = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                warnings.append("Could not parse Metadata/project_settings.config")
        else:
            warnings.append("Archive has no Metadata/project_settings.config")

        has_layer_ranges = "Metadata/layer_config_ranges.xml" in names
        if has_layer_ranges and len(slice_objects) > 1:
            warnings.append(
                "Metadata/layer_config_ranges.xml present on a multi-object plate "
                "(can desync height ranges or hollow support bases)"
            )

    printer_model = settings.get("printer_model")
    if expected_printer:
        norm_expected = expected_printer.strip()
        acceptable = {norm_expected, f"Bambu Lab {norm_expected}"}
        if printer_model not in acceptable:
            errors.append(f"Target printer mismatch: archive has {printer_model!r}, expected {expected_printer!r}")

    brim_type = _first_scalar(settings.get("brim_type"))
    brim_width = _to_float(settings.get("brim_width"))
    brim_gap = _to_float(settings.get("brim_object_gap"))
    efc = _to_float(settings.get("elefant_foot_compensation"))
    enable_support = str(_first_scalar(settings.get("enable_support")) or "0") in ("1", "true", "True")
    support_type = str(_first_scalar(settings.get("support_type")) or "")
    tree_walls = _to_int(settings.get("tree_support_wall_count"))
    support_speed = _to_float(settings.get("support_speed"))
    slow_layer_time = _to_float(settings.get("slow_down_layer_time"))

    if brim_type and brim_type != "no_brim" and brim_gap == 0.0 and efc is not None and efc > 0.0:
        warnings.append(
            f"Secret brim air-gap: brim_object_gap=0 with elefant_foot_compensation={efc} mm "
            "pulls Layer-1 outer wall away from the welded brim; set elefant_foot_compensation=0 for welded brims"
        )

    if enable_support and "tree" in support_type.lower() and (tree_walls is None or tree_walls < 2):
        warnings.append(
            f"Weak tree support walls: tree_support_wall_count={tree_walls!r} (< 2); "
            "set tree_support_wall_count=2 to prevent hollow trunk collapse"
        )

    if enable_support and support_speed is not None and support_speed > 80.0:
        warnings.append(
            f"High support_speed={support_speed} mm/s (> 80 mm/s) risks chordal stringing and collapsed trees"
        )

    gcode_info = parse_gcode(gcode_bytes.decode("utf-8", errors="replace"))
    start = gcode_info["start_gcode"]

    if start["saw_inch_g20"]:
        errors.append("G20 (inch units) detected in G-code")
    if not start["has_g28"]:
        errors.append("Start G-code is missing G28 homing command (check flattened machine preset includes)")
    if not start["nozzle_temps_c"]:
        errors.append("Start G-code has no M104/M109 nozzle heating command (risk of cold air-printing)")
    if not cold_bed and not start["bed_temps_c"]:
        errors.append("Start G-code has no M140/M190 bed heating command")
    if gcode_info["layers_counted"] <= 0 or gcode_info["extrusion_moves"] <= 0:
        errors.append("No extrusion moves found in G-code")
    if (
        gcode_info["layers_header"] is not None
        and gcode_info["layers_counted"] != gcode_info["layers_header"]
    ):
        errors.append(
            f"Layer count mismatch: counted {gcode_info['layers_counted']} CHANGE_LAYER markers "
            f"vs header total {gcode_info['layers_header']}"
        )

    if gcode_info["gcode_object_ids"]:
        missing_in_slice = set(gcode_info["gcode_object_ids"]) - set(slice_ids)
        if missing_in_slice:
            errors.append(
                f"G-code references object IDs missing from slice_info.config: {sorted(missing_in_slice)}"
            )

    support_moves = (
        gcode_info["feature_moves"].get("Support", 0)
        + gcode_info["feature_moves"].get("Support interface", 0)
    )
    if no_supports and support_moves > 0:
        errors.append(f"Expected zero supports (--no-supports), found {support_moves} support extrusion moves")

    return {
        "file": str(path),
        "plate": plate,
        "slice_sha256": archive_sha256,
        "gcode_sha256": gcode_sha256,
        "gcode_md5_matches": md5_matches,
        "gcode_size_mb": gcode_mb,
        "printer_model": printer_model,
        "printer_model_id": printer_model_id or None,
        "has_layer_config_ranges": has_layer_ranges,
        "key_settings": {
            "layer_height": _first_scalar(settings.get("layer_height")),
            "nozzle_diameter": _first_scalar(settings.get("nozzle_diameter")),
            "brim_type": brim_type,
            "brim_width": brim_width,
            "brim_object_gap": brim_gap,
            "elefant_foot_compensation": efc,
            "enable_support": enable_support,
            "support_type": support_type or None,
            "tree_support_wall_count": tree_walls,
            "support_speed": support_speed,
            "slow_down_layer_time": slow_layer_time,
        },
        "skip_objects_authoritative": slice_objects,
        "bbox_id_differs_from_identify_id": bbox_id_mismatch,
        "gcode": gcode_info,
        "support_moves": support_moves,
        "warnings": warnings,
        "errors": errors,
        "passed": len(errors) == 0,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline forensic audit for Bambu Studio .gcode.3mf files.")
    parser.add_argument("plate_3mf", type=Path, help="Path to sliced .gcode.3mf file.")
    parser.add_argument("--plate", type=int, default=1, help="Plate number inside the 3MF (default: 1).")
    parser.add_argument("--printer", default=None, help="Expected printer model (e.g. 'A1' or 'Bambu Lab A1').")
    parser.add_argument("--no-supports", action="store_true", help="Fail if any support extrusion paths exist.")
    parser.add_argument("--cold-bed", action="store_true", help="Allow missing M140/M190 bed heating commands.")
    parser.add_argument(
        "--max-gcode-mb",
        type=float,
        default=85.0,
        help="Warn if uncompressed G-code exceeds this size in MB (default: 85).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any warnings are present in addition to errors.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output JSON (default; accepted for CLI consistency).",
    )
    args = parser.parse_args(argv)

    report = audit_3mf(
        args.plate_3mf,
        plate=args.plate,
        expected_printer=args.printer,
        no_supports=args.no_supports,
        cold_bed=args.cold_bed,
        max_gcode_mb=args.max_gcode_mb,
    )
    if report["errors"]:
        report["hint"] = "Fix errors and re-slice with flattened presets (see references/bambu-gotchas.md)."
    elif report["warnings"]:
        report["hint"] = "Review warnings against references/bambu-gotchas.md before uploading."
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
                    "hint": "audit_3mf.py audits sliced .gcode.3mf files; for unsliced Project .3mf files use scripts/farm_3mf.py.",
                },
                indent=2,
            )
        )
        sys.exit(1)

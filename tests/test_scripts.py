#!/usr/bin/env python3
"""Offline stdlib test suite for all scripts in bambu-lab-agent-skill."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def make_cube_tris(size: float = 10.0, offset=(5.0, -3.0, 2.5)):
    ox, oy, oz = offset
    x0, x1 = ox, ox + size
    y0, y1 = oy, oy + size
    z0, z1 = oz, oz + size
    v = [
        (x0, y0, z0),
        (x1, y0, z0),
        (x1, y1, z0),
        (x0, y1, z0),
        (x0, y0, z1),
        (x1, y0, z1),
        (x1, y1, z1),
        (x0, y1, z1),
    ]
    # Outward CCW faces
    faces = [
        (0, 2, 1), (0, 3, 2),  # bottom (-Z)
        (4, 5, 6), (4, 6, 7),  # top (+Z)
        (0, 1, 5), (0, 5, 4),  # front (-Y)
        (2, 3, 7), (2, 7, 6),  # back (+Y)
        (0, 4, 7), (0, 7, 3),  # left (-X)
        (1, 2, 6), (1, 6, 5),  # right (+X)
    ]
    return [(v[a], v[b], v[c]) for a, b, c in faces]


def write_ascii_stl(path: Path, tris) -> None:
    lines = ["solid cube"]
    for a, b, c in tris:
        lines.append("  facet normal 0 0 0")
        lines.append("    outer loop")
        for p in (a, b, c):
            lines.append(f"      vertex {p[0]} {p[1]} {p[2]}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid cube")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_binary_stl(path: Path, tris) -> None:
    header = b"test binary stl".ljust(80, b"\0")
    chunks = [header, struct.pack("<I", len(tris))]
    for a, b, c in tris:
        chunks.append(struct.pack("<12fH", 0, 0, 0, *a, *b, *c, 0))
    path.write_bytes(b"".join(chunks))


def build_sample_3mf(
    path: Path,
    *,
    printer_model: str = "Bambu Lab A1",
    printer_model_id: str = "N2S",
    extra_settings: dict | None = None,
    include_start_heat: bool = True,
    corrupt_md5: bool = False,
    bbox_id_override: int | None = None,
    include_layer_ranges: bool = False,
    include_support_moves: bool = False,
) -> None:
    settings = {
        "printer_model": printer_model,
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.2",
        "brim_type": "outer_only",
        "brim_width": "10",
        "brim_object_gap": "0",
        "elefant_foot_compensation": "0",
        "enable_support": "1" if include_support_moves else "0",
        "support_type": "tree(manual)" if include_support_moves else "normal(auto)",
        "tree_support_wall_count": "2",
        "support_speed": ["60"],
        "slow_down_layer_time": ["22"],
    }
    if extra_settings:
        settings.update(extra_settings)

    gcode_lines = [
        "; total layer number: 2",
        "G90",
        "M83",
    ]
    if include_start_heat:
        gcode_lines += [
            "G28",
            "G29",
            "M140 S75",
            "M190 S75",
            "M104 S245",
            "M109 S245",
        ]
    gcode_lines += [
        "; CHANGE_LAYER",
        "; start printing object, unique label id: 66",
        "; FEATURE: Outer wall",
        "G1 X10 Y10 Z.2 F1200",
        "G1 X30 Y10 E1.25",
        "G1 X30 Y30 E1.25",
        "; stop printing object",
    ]
    if include_support_moves:
        gcode_lines += [
            "; FEATURE: Support",
            "G1 X35 Y10 Z.2",
            "G1 X40 Y10 E0.5",
        ]
    gcode_lines += [
        "; CHANGE_LAYER",
        "; start printing object, unique label id: 66",
        "; FEATURE: Outer wall",
        "G1 X10 Y10 Z.4",
        "G2 X30 Y10 I10 J0 E1.5",
        "; stop printing object",
    ]
    gcode_bytes = ("\n".join(gcode_lines) + "\n").encode("utf-8")
    md5_hex = hashlib.md5(gcode_bytes).hexdigest()
    if corrupt_md5:
        md5_hex = "0" * 32

    slice_info = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="{printer_model_id}"/>
    <object identify_id="66" name="test_part.stl" skipped="false"/>
  </plate>
</config>
"""
    plate_json = {
        "bbox_objects": [
            {"id": bbox_id_override if bbox_id_override is not None else 66, "name": "test_part.stl"}
        ]
    }

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(settings))
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("Metadata/plate_1.gcode", gcode_bytes)
        zf.writestr("Metadata/plate_1.gcode.md5", md5_hex)
        zf.writestr("Metadata/plate_1.json", json.dumps(plate_json))
        if include_layer_ranges:
            zf.writestr("Metadata/layer_config_ranges.xml", "<objects/>")


class ScriptTests(unittest.TestCase):
    def run_script(self, name: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / name), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_prep_stl_ascii_and_binary_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tris = make_cube_tris(size=20.0, offset=(12.3, -7.7, 4.2))
            src = tmp_dir / "cube_ascii.stl"
            dst = tmp_dir / "cube_clean.stl"
            write_ascii_stl(src, tris)

            res = self.run_script("prep_stl.py", str(src), str(dst), "--strict")
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["format_in"], "ascii")
            self.assertTrue(data["watertight_input"])
            self.assertEqual(data["extents_mm"], [20.0, 20.0, 20.0])
            self.assertAlmostEqual(data["volume_cm3"], 8.0, places=3)
            self.assertEqual(data["bounds_mm"]["min"][2], 0.0)

            # Re-inspect cleaned binary STL
            chk = self.run_script("prep_stl.py", str(dst), "--check", "--strict")
            self.assertEqual(chk.returncode, 0, chk.stderr)
            chk_data = json.loads(chk.stdout)
            self.assertEqual(chk_data["format_in"], "binary")
            self.assertTrue(chk_data["watertight_input"])

    def test_prep_stl_strict_rejects_open_mesh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tris = make_cube_tris(size=10.0)[:-1]  # drop 1 face -> open mesh
            src = tmp_dir / "open.stl"
            write_binary_stl(src, tris)

            res = self.run_script("prep_stl.py", str(src), "--check", "--strict", "--json")
            self.assertEqual(res.returncode, 1)
            data = json.loads(res.stdout)
            self.assertFalse(data["watertight_input"])
            self.assertGreater(data["open_edges"], 0)

    def test_flatten_preset_resolves_inherits_and_include(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "BBL" / "machine"
            prof.mkdir(parents=True)
            (prof / "base.json").write_text(
                json.dumps(
                    {
                        "name": "base",
                        "instantiation": "false",
                        "bed_shape": "0x0,256x256",
                        "nozzle": "0.4",
                        "z_hop": ["0.2"],
                    }
                ),
                encoding="utf-8",
            )
            (prof / "start_tpl.json").write_text(
                json.dumps(
                    {
                        "name": "start_tpl",
                        "instantiation": "false",
                        "machine_start_gcode": "G28\nM109 S245",
                    }
                ),
                encoding="utf-8",
            )
            (prof / "a1.json").write_text(
                json.dumps(
                    {
                        "name": "Bambu Lab A1 0.4 nozzle",
                        "instantiation": "true",
                        "inherits": "base",
                        "include": "['start_tpl']",
                        "printer_model": "Bambu Lab A1",
                    }
                ),
                encoding="utf-8",
            )
            out = Path(tmp) / "flat.json"
            res = self.run_script(
                "flatten_preset.py",
                "machine",
                "Bambu Lab A1 0.4 nozzle",
                str(out),
                "--profiles-dir",
                str(Path(tmp) / "BBL"),
                "--set",
                "z_hop=0.4",
                "--set",
                "brim_width=10",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            flat = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(flat["machine_start_gcode"], "G28\nM109 S245")
            self.assertEqual(flat["bed_shape"], "0x0,256x256")
            self.assertEqual(flat["z_hop"], ["0.4"])
            self.assertEqual(flat["brim_width"], "10")
            self.assertNotIn("inherits", flat)
            self.assertNotIn("include", flat)

            listed = self.run_script(
                "flatten_preset.py",
                "machine",
                "--list",
                "--json",
                "--profiles-dir",
                str(Path(tmp) / "BBL"),
            )
            self.assertEqual(listed.returncode, 0)
            self.assertEqual(json.loads(listed.stdout)["presets"], ["Bambu Lab A1 0.4 nozzle"])

    def test_audit_3mf_clean_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate = Path(tmp) / "clean.gcode.3mf"
            build_sample_3mf(plate)
            res = self.run_script("audit_3mf.py", str(plate), "--printer", "A1", "--no-supports", "--strict")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            report = json.loads(res.stdout)
            self.assertTrue(report["passed"])
            self.assertTrue(report["gcode_md5_matches"])
            self.assertEqual(report["gcode"]["layers_counted"], 2)
            self.assertEqual(report["gcode"]["arc_moves"], 1)
            self.assertEqual(report["gcode"]["extrusion_extents_mm"], [20.0, 20.0, 0.2])

    def test_audit_3mf_catches_traps_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate = Path(tmp) / "bad.gcode.3mf"
            build_sample_3mf(
                plate,
                include_start_heat=False,
                corrupt_md5=True,
                bbox_id_override=53,
                include_support_moves=True,
                extra_settings={
                    "elefant_foot_compensation": "0.15",
                    "tree_support_wall_count": "-1",
                    "support_speed": ["120"],
                },
            )
            res = self.run_script("audit_3mf.py", str(plate), "--printer", "A1", "--no-supports")
            self.assertEqual(res.returncode, 1)
            report = json.loads(res.stdout)
            self.assertFalse(report["passed"])
            errors = " | ".join(report["errors"])
            warnings = " | ".join(report["warnings"])
            self.assertIn("mismatch", errors)
            self.assertIn("G28", errors)
            self.assertIn("nozzle heating", errors)
            self.assertIn("Expected zero supports", errors)
            self.assertIn("Secret brim air-gap", warnings)
            self.assertIn("Weak tree support walls", warnings)
            self.assertIn("High support_speed", warnings)
            self.assertIn("bbox_objects[].id differs", warnings)

    def test_previous_print_gate_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            plate = tmp_dir / "next.gcode.3mf"
            build_sample_3mf(plate)

            watch = tmp_dir / "watch"
            run_dir = watch / "runs" / "20261231-080000"
            run_dir.mkdir(parents=True)
            (run_dir / "status.json").write_text(
                json.dumps(
                    {
                        "A1": {
                            "subtask_name": "prev_plate",
                            "gcode_state": "FINISH",
                            "mc_percent": 100,
                            "layer_num": 50,
                            "total_layer_num": 50,
                            "camera_ok": True,
                            "s_obj": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            (run_dir / "A1.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (run_dir / "visual.md").write_text("Clean finish, zero edge lift.\n", encoding="utf-8")

            # Supports --watch-dir alias AND case-insensitive --printer a1
            snap = self.run_script(
                "previous_print.py",
                "--watch-dir",
                str(watch),
                "--printer",
                "a1",
                "--job",
                "prev_plate",
                "--plate",
                str(plate),
            )
            self.assertEqual(snap.returncode, 0, snap.stderr)
            review = json.loads(snap.stdout)
            review_file = tmp_dir / "review.json"
            review_file.write_text(json.dumps(review), encoding="utf-8")

            # Unfilled review must HOLD (exit 2) and support --json
            hold = self.run_script(
                "previous_print.py",
                "--watch-dir",
                str(watch),
                "--printer",
                "a1",
                "--job",
                "prev_plate",
                "--plate",
                str(plate),
                "--check",
                str(review_file),
                "--json",
            )
            self.assertEqual(hold.returncode, 2)
            hold_doc = json.loads(hold.stdout)
            self.assertFalse(hold_doc["ok"])
            self.assertEqual(hold_doc["decision"], "hold")

            # Completed review must PASS (exit 0)
            review.update(
                observed="Prior plate finished 50/50 cleanly.",
                learned="0-gap brim held with zero corner lift.",
                keep_or_change="Keep identical brim and layer height.",
                verify_next="Check Layer-1 adhesion and extrusion flow.",
                unresolved="None.",
                decision="reviewed",
            )
            review_file.write_text(json.dumps(review), encoding="utf-8")
            ok = self.run_script(
                "previous_print.py",
                "--watch-dir",
                str(watch),
                "--printer",
                "a1",
                "--job",
                "prev_plate",
                "--plate",
                str(plate),
                "--check",
                str(review_file),
                "--json",
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            ok_doc = json.loads(ok.stdout)
            self.assertTrue(ok_doc["ok"])
            self.assertIn("No print authority", ok_doc["message"])

            # Re-slicing the next plate must invalidate the saved review
            build_sample_3mf(plate, extra_settings={"brim_width": "12"})
            stale = self.run_script(
                "previous_print.py",
                "--watch-dir",
                str(watch),
                "--printer",
                "a1",
                "--job",
                "prev_plate",
                "--plate",
                str(plate),
                "--check",
                str(review_file),
            )
            self.assertEqual(stale.returncode, 2)
            self.assertIn("stale", stale.stdout.lower())


if __name__ == "__main__":
    unittest.main()

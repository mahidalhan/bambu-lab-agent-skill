#!/usr/bin/env python3
"""Offline stdlib unit tests for scripts/farm_3mf.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def build_project_3mf(
    path: Path,
    *,
    include_gcode: bool = False,
    designer: str = "",
    source_file: str = "part.stl",
    include_settings: bool = True,
    extra_settings: dict | None = None,
    mirrored: bool = False,
) -> None:
    model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
  <metadata name="Application">BambuStudio-02.09.01.70</metadata>
  <metadata name="Designer">{designer}</metadata>
  <metadata name="DesignerUserId">{'12345678' if designer else ''}</metadata>
  <metadata name="Origin">{'/Users/example/private-dir' if designer else ''}</metadata>
  <resources>
    <object id="2" type="model">
      <components>
        <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 10 10 10"/>
      </components>
    </object>
  </resources>
  <build>
    <item objectid="2" transform="{'-1 0 0 0 1 0 0 0 1 100 100 0' if mirrored else '1 0 0 0 1 0 0 0 1 100 100 0'}" printable="1"/>
  </build>
</model>
"""
    # Cube centered at origin with half-size 10 -> shifted +10 in component -> Z in [0, 20]
    obj_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" type="model">
      <mesh>
        <vertices>
          <vertex x="-10" y="-10" z="-10"/><vertex x="10" y="-10" z="-10"/>
          <vertex x="10" y="10" z="-10"/><vertex x="-10" y="10" z="-10"/>
          <vertex x="-10" y="-10" z="10"/><vertex x="10" y="-10" z="10"/>
          <vertex x="10" y="10" z="10"/><vertex x="-10" y="10" z="10"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="3" v3="2"/>
          <triangle v1="4" v2="5" v3="6"/><triangle v1="4" v2="6" v3="7"/>
        </triangles>
      </mesh>
    </object>
  </resources>
</model>
"""
    model_settings = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="part.stl"/>
    <part id="1" subtype="normal_part">
      <metadata key="source_file" value="{source_file}"/>
    </part>
  </object>
</config>
"""
    settings = {
        "printer_model": "Bambu Lab A1",
        "nozzle_diameter": ["0.4"],
        "filament_type": ["PETG"],
        "curr_bed_type": "Textured PEI Plate",
        "layer_height": "0.2",
        "wall_loops": "4",
        "sparse_infill_density": "25%",
        "sparse_infill_pattern": "gyroid",
        "enable_support": "0",
        "support_type": "tree(auto)",
        "seam_position": "aligned",
        "brim_type": "outer_only",
        "brim_width": "8",
        "brim_object_gap": "0",
    }
    if extra_settings:
        settings.update(extra_settings)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", model_xml)
        zf.writestr("3D/Objects/object_1.model", obj_xml)
        zf.writestr("Metadata/model_settings.config", model_settings)
        if include_settings:
            zf.writestr("Metadata/project_settings.config", json.dumps(settings))
        if include_gcode:
            zf.writestr("Metadata/plate_1.gcode", "; gcode\nG28\n")
            zf.writestr("Metadata/plate_1.gcode.md5", "deadbeef")


class Farm3MFTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "farm_3mf.py"), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_clean_project_3mf_passes_and_emits_handoff_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "project.3mf"
            build_project_3mf(p)
            res = self.run_cli(str(p), "--strict", "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            data = json.loads(res.stdout)
            self.assertTrue(data["passed"])
            self.assertEqual(data["kind"], "project_3mf")
            self.assertEqual(data["geometry"]["part_count"], 1)
            self.assertEqual(data["geometry"]["extents_mm"], [20.0, 20.0, 20.0])
            self.assertEqual(data["geometry"]["min_z_mm"], 0.0)
            self.assertEqual(data["metadata_leaks"], [])
            self.assertIn("20.0 x 20.0 x 20.0 mm", data["handoff_summary"])
            self.assertIn("slicer preview screenshot", data["handoff_summary"])

    def test_rejects_embedded_gcode_unless_allow_sliced_or_strip_gcode(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sliced.gcode.3mf"
            out = Path(tmp) / "clean-farm.3mf"
            build_project_3mf(p, include_gcode=True)

            # Default rejects embedded G-code with exit 1
            bad = self.run_cli(str(p))
            self.assertEqual(bad.returncode, 1)
            data = json.loads(bad.stdout)
            self.assertFalse(data["passed"])
            self.assertIn("Embedded G-code found", " ".join(data["errors"]))

            # --allow-sliced accepts
            ok = self.run_cli(str(p), "--allow-sliced")
            self.assertEqual(ok.returncode, 0, ok.stdout)
            self.assertEqual(json.loads(ok.stdout)["kind"], "sliced_gcode_3mf")

            # --scrub --strip-gcode converts into clean unsliced Project .3mf
            stripped = self.run_cli(str(p), "--scrub", "--strip-gcode", "--out", str(out), "--strict")
            self.assertEqual(stripped.returncode, 0, stripped.stdout)
            sdata = json.loads(stripped.stdout)
            self.assertEqual(sdata["kind"], "project_3mf")
            self.assertEqual(sdata["gcode_members"], [])
            self.assertTrue(sdata["scrubbed_output"]["stripped_gcode"])

    def test_detects_and_scrubs_personal_metadata_and_local_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirty = Path(tmp) / "dirty.3mf"
            clean = Path(tmp) / "clean.3mf"
            build_project_3mf(
                dirty,
                designer="Alice Builder",
                source_file="/Users/alice/secret-project/bracket.stl",
            )
            # Dirty file triggers --strict exit 1 and reports leaks
            chk = self.run_cli(str(dirty), "--strict")
            self.assertEqual(chk.returncode, 1)
            cdata = json.loads(chk.stdout)
            self.assertGreaterEqual(len(cdata["metadata_leaks"]), 3)

            # Scrubbing clears all metadata leaks and passes --strict
            sc = self.run_cli(str(dirty), "--scrub", "--out", str(clean), "--strict")
            self.assertEqual(sc.returncode, 0, sc.stdout)
            sdata = json.loads(sc.stdout)
            self.assertEqual(sdata["metadata_leaks"], [])
            with zipfile.ZipFile(clean) as zf:
                ms = zf.read("Metadata/model_settings.config").decode("utf-8")
                self.assertIn('value="bracket.stl"', ms)
                self.assertNotIn("/Users/alice", ms)

    def test_rejects_missing_settings_and_mirrored_transform(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "broken.3mf"
            build_project_3mf(p, include_settings=False, mirrored=True)
            res = self.run_cli(str(p))
            self.assertEqual(res.returncode, 1)
            errs = " ".join(json.loads(res.stdout)["errors"])
            self.assertIn("Missing Metadata/project_settings.config", errs)
            self.assertIn("mirrored", errs)


if __name__ == "__main__":
    unittest.main()

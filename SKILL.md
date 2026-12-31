---
name: bambu-lab-agent-skill
description: Prevent FDM spaghetti on Bambu Lab printers (A1, P1S, X1C, H2D) when driving prints through AI agents. Enforces STL dimension readback, headless Bambu Studio CLI preset flattening, offline G-code audits, prior-print reviews, physical extrusion checks, and camera/skip-object forensics. Excludes software spaghetti and food.
license: MIT
---

# Bambu Spaghetti Prevention & Pre-Print Safety Gate

Target zero spaghetti incidents on Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`). Never let an agent blindly click Print in the Bambu Studio GUI or dispatch an unverified slice.

Use the workflow below for every new print, repeat plate, retry, watcher handoff, near miss, or spaghetti incident. For the core incident-forensics and pre-print review procedure, see [skills/spaghetti/SKILL.md](skills/spaghetti/SKILL.md). For Bambu-specific slicing, camera, and LAN dispatch traps, see [references/bambu-gotchas.md](references/bambu-gotchas.md).

## End-to-End Safe Print Pipeline

1. **Sanitize STL & read real millimeters back before slicing:**
   Run [scripts/prep_stl.py](scripts/prep_stl.py) to check watertightness, drop the mesh to `Z = 0`, and print exact `extents_mm` and `volume_cm3`. Always read the bounding dimensions back to the operator before committing filament.
   ```bash
   python3 scripts/prep_stl.py model.stl model-clean.stl --strict
   ```
2. **Flatten Bambu presets for headless CLI (never merge `inherits` manually):**
   Run [scripts/flatten_preset.py](scripts/flatten_preset.py) so both `inherits` chains AND `include` templates resolve cleanly. Dropping `include` templates silently omits start G-code heating/homing commands and causes cold air-printing.
   ```bash
   python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
   python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json
   python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json
   ```
3. **Slice headlessly with an isolated `--datadir`:**
   ```bash
   /Applications/BambuStudio.app/Contents/MacOS/BambuStudio \
     --datadir ./out/data \
     --load-settings "prof/machine.json;prof/process.json" \
     --load-filaments "prof/filament.json" \
     --arrange 0 --orient 0 --slice 1 \
     --export-3mf plate.gcode.3mf --outputdir ./out \
     model-clean.stl
   ```
4. **Audit the sliced `.gcode.3mf` offline:**
   Run [scripts/audit_3mf.py](scripts/audit_3mf.py) before touching the printer. It checks embedded G-code MD5 integrity, start G-code homing and heating commands, layer counts, extrusion XYZ bounds, hidden slicer traps (`elefant_foot_compensation > 0` breaking a `0`-gap welded brim, single-wall hollow tree supports, `layer_config_ranges.xml`, oversized G-code for ESP32 printers), and authoritative `skip_objects` IDs.
   ```bash
   python3 scripts/audit_3mf.py ./out/plate.gcode.3mf --printer A1 --strict
   ```
5. **Review the previous print on that exact printer:**
   Follow [skills/spaghetti/SKILL.md](skills/spaghetti/SKILL.md) before every plate — even after a clean finish or between identical repeats. For watcher folders with `runs/*/status.json`, enforce the offline snapshot gate with [scripts/previous_print.py](scripts/previous_print.py):
   ```bash
   python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json
   # Fill observed / learned / keep_or_change / verify_next / unresolved, set decision="reviewed"
   python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json
   ```
6. **Verify physical readiness + live extrusion + explicit operator go:**
   - **Mandatory physical extrusion check:** Before each run on each printer (including repeats), load or purge filament and visually confirm plastic really comes out of the nozzle, then wipe loose residue. A filament runout sensor or a planned start purge does not prove flow.
   - **4-point operator readiness checklist:** Confirm freshly for this plate that (1) the build plate is clear, (2) the intended filament is loaded and flows, (3) the expected build plate is fitted cleanly, and (4) the sliced toolpaths were reviewed. Never reuse a prior run's bed-clear confirmation.
   - **Explicit human authorization:** Never upload or start a print without the operator's clear approval for that exact file. Verify FTPS uploads with full SHA-256 readback before dispatching, send `timelapse: false` unless explicitly wanted, and never auto-resend after an uncertain start command.

## Camera Monitoring, `skip_objects`, and Incident Forensics

- **Authoritative `skip_objects` IDs:** Always read `<object identify_id="..." name="..."/>` from `Metadata/slice_info.config` and verify `; start printing object, unique label id: <ID>` in `Metadata/plate_1.gcode`. Never use `bbox_objects[].id` from `Metadata/plate_1.json`.
- **Camera axis orientation (both mounted on `-X` left looking `+X` right):**
  - **Bambu A1:** left of frame = `-Y` front, right of frame = `+Y` back, closer = `-X`, farther = `+X`.
  - **Bambu P1S:** left of frame = `+Y` rear wall, right of frame = `-Y` front glass door, closer = `-X`, farther = `+X`.
- **Wait for confirmation after skip/resume:** Bambu printers may finish the current layer or pause once more before skipping takes effect. Confirm on a fresh camera frame that the skipped object stops growing and no loose filament drags across surviving parts.
- **Forensic rule:** Reconstruct every detachment, support collapse, nozzle catch, or spaghetti incident from earliest evidence -> smallest corrective fix -> controlled verification test. Keep unproven causes open and never promise zero failure probability.

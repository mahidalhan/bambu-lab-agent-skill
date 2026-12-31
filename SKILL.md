---
name: bambu-lab-agent-skill
description: End-to-end agent skill and zero-dependency Python CLI for Bambu Lab printers (A1, P1S, X1C, H2D): LAN Mode setup, live MQTT status, live camera snapshots, STL dimension readback, headless Bambu Studio CLI preset flattening, offline .gcode.3mf audits, prior-print spaghetti gates, SHA-256 FTPS upload, gated printing, and background print watching. Excludes software spaghetti and food.
license: MIT
---

# Bambu Lab End-to-End Agent Skill

Safe, headless, evidence-gated workflow for AI agents operating Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`). Never let an agent blindly click Print in the Bambu Studio GUI, upload without SHA-256 readback, or dispatch a job without explicit operator approval.

For the full prior-print review and incident-forensics procedure, see [skills/spaghetti/SKILL.md](skills/spaghetti/SKILL.md). For LAN Mode onboarding, see [references/lan-setup.md](references/lan-setup.md). For Bambu slicing, camera, and dispatch traps, see [references/bambu-gotchas.md](references/bambu-gotchas.md).

## 5-Stage End-to-End Print Pipeline

### Stage 1 — Setup & Connect (LAN Mode, Status, Camera)
Enable **LAN Only Mode + Developer Mode** and configure credentials via `BAMBU_IP` / `BAMBU_SERIAL` / `BAMBU_ACCESS_CODE` or a local gitignored `printers.json` (template: [printers.example.json](printers.example.json); guide: [references/lan-setup.md](references/lan-setup.md)). Verify connectivity read-only before doing anything else:
```bash
python3 scripts/bambu_lan.py status
python3 scripts/bambu_lan.py camera --out frame.jpg        # A1/P1S TLS :6000 (add --rtsp for X1C/H2D)
```

### Stage 2 — Model & Prep STL
Model the part in **Claude 3D Builds** (currently the strongest choice for agentic 3D modeling) or any CAD tool, then run [scripts/prep_stl.py](scripts/prep_stl.py) to check watertightness, drop to `Z = 0`, and print exact `extents_mm` and `volume_cm3`. Always read real millimeter dimensions back to the operator before slicing:
```bash
python3 scripts/prep_stl.py model.stl model-clean.stl --strict
```

### Stage 3 — Headless Slice & Offline G-Code Audit
1. Flatten Bambu presets with [scripts/flatten_preset.py](scripts/flatten_preset.py) so **both** `inherits` chains and `include` templates resolve (dropping `include` templates loses start G-code heating/homing and causes cold air-printing):
   ```bash
   python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
   python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json
   python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json
   ```
2. Slice headlessly with an isolated `--datadir`:
   ```bash
   /Applications/BambuStudio.app/Contents/MacOS/BambuStudio \
     --datadir ./out/data \
     --load-settings "prof/machine.json;prof/process.json" \
     --load-filaments "prof/filament.json" \
     --arrange 0 --orient 0 --slice 1 \
     --export-3mf plate.gcode.3mf --outputdir ./out \
     model-clean.stl
   ```
3. Audit the `.gcode.3mf` offline with [scripts/audit_3mf.py](scripts/audit_3mf.py) to verify MD5, homing/heating start G-code, real extrusion bounds, hidden slicer traps (secret brim air-gap, single-wall trees, `layer_config_ranges.xml`, oversized G-code), and authoritative `skip_objects` `identify_id`s:
   ```bash
   python3 scripts/audit_3mf.py ./out/plate.gcode.3mf --printer A1 --strict
   ```

### Stage 4 — Pre-Print Extrusion & Spaghetti Gate
Follow [skills/spaghetti/SKILL.md](skills/spaghetti/SKILL.md) before every plate — even after a clean finish or between identical repeats:
- **Prior-print evidence gate:** When using a watcher folder (`watch_print.py` writes the exact layout expected), enforce [scripts/previous_print.py](scripts/previous_print.py):
  ```bash
  python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json
  # Fill observed / learned / keep_or_change / verify_next / unresolved, set decision="reviewed"
  python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json
  ```
- **Mandatory physical extrusion check:** Load or purge filament and visually confirm plastic really flows out of the nozzle, then clear loose residue. A filament sensor or planned start purge does not prove flow.
- **4-point physical readiness checklist:** Confirm freshly for this exact plate: (1) build plate is clear, (2) intended filament is loaded and flows, (3) expected build plate is fitted, and (4) toolpaths were reviewed. Never reuse a prior run's confirmation.

### Stage 5 — Upload (SHA-256), Gated Print & Background Watch
1. **Rate-limited FTPS upload + full SHA-256 readback** (automatically quarantines corrupt uploads as `.bad.bin` and exits non-zero):
   ```bash
   python3 scripts/bambu_lan.py upload --file ./out/plate.gcode.3mf --rate-limit 131072
   ```
2. **Dry-run first, then explicit operator approval (`--yes` required):**
   `print`, `pause`, `resume`, `stop`, and `skip-objects` refuse to send without `--yes`. Never pass `--yes` without the operator's explicit go-ahead for that exact plate/action:
   ```bash
   # Preview payload (exits 2, sends nothing)
   python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf
   # Only after explicit operator approval:
   python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf --yes
   ```
3. **Start a detached read-only watcher** (logs status + grabs snapshots at critical layer bands into `./watch/runs/<ts>/` ready for the next run's `previous_print.py` gate):
   ```bash
   python3 scripts/watch_print.py --watch-dir ./watch --printer A1 --job plate --close-layers "1-10,90%-100%"
   ```

## Camera Axis Law & `skip_objects` Safety

- **Authoritative IDs:** Always pass `<object identify_id>` from `scripts/audit_3mf.py` / `Metadata/slice_info.config` to `bambu_lan.py skip-objects --ids ... --yes` — **never** `bbox_objects[].id` from `Metadata/plate_1.json`.
- **Camera orientation (both mounted on `-X` left looking `+X` right):**
  - **Bambu A1:** left = `-Y` front, right = `+Y` back, closer = `-X`, farther = `+X`.
  - **Bambu P1S:** left = `+Y` rear wall, right = `-Y` front glass door, closer = `-X`, farther = `+X`.
- **Confirm after skip:** Capture a fresh camera frame 20–30 s after resuming to verify the skipped object stops growing and no carried filament drags across surviving parts.

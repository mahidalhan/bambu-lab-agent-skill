---
name: bambu-lab-agent-skill
description: End-to-end agent skill and zero-dependency Python CLI for Bambu Lab printers (A1, P1S, X1C, H2D) and external 3D print-farm .3mf handoff. Handles preflight doctor checks, LAN Mode status and camera snapshots, STL dimension readback, headless Bambu Studio CLI slicing or Project .3mf export, offline .gcode.3mf and farm .3mf audits, prior-print spaghetti gates, SHA-256 FTPS upload, gated printing, and background print watching. Excludes software spaghetti and food.
license: MIT
---

# Bambu Lab & 3D Print-Farm Agent Skill

Run zero-dependency, evidence-gated 3D printing workflows without brittle GUI clicking, silent starts, raw-STL farm mistakes, or surprise spaghetti.

## Routing Tree (Pick One Path First)

- **Path A — Printing on your own Bambu Lab printer (`A1`, `P1S`, `X1C`, `H2D`):**
  `doctor` → `prep_stl.py` → `flatten_preset.py` → headless Bambu CLI (`--slice 1`) → `audit_3mf.py` → `previous_print.py` + live extrusion check → `bambu_lan.py upload` → `print --yes` → `watch_print.py`
- **Path B — Sending parts to an external 3D print farm (Project `.3mf`, NEVER raw `.stl`):**
  `doctor --offline` → `prep_stl.py` → `flatten_preset.py` → headless Bambu CLI (**omit `--slice`**, set `curr_bed_type`) → `farm_3mf.py --scrub --out clean-farm.3mf` → send clean `.3mf` + `handoff_summary` + request vendor slicer screenshot before printing. See [references/print-farm-handoff.md](references/print-farm-handoff.md).
- **Path C — Mid-print failure, spaghetti, or object skip:**
  `bambu_lan.py status` + `camera` → map A1/P1S camera axis law → get `identify_id` from `audit_3mf.py` → `bambu_lan.py pause --yes` / `skip-objects --ids ... --yes` → run incident forensics in [skills/spaghetti/SKILL.md](skills/spaghetti/SKILL.md).

## CLI Contract & Safety Invariants (All 7 Scripts)

- **Exit codes:** `0` = pass/ok · `1` = runtime, network, or check/audit failure · `2` = safety-gate refusal (missing `--yes`, `previous_print.py` HOLD) or CLI usage error.
- **Machine-readable JSON:** Every script prints JSON (pass `--json` anywhere for uniform output) and returns an actionable `hint` on failure.
- **No silent control:** `print`, `pause`, `resume`, `stop`, and `skip-objects` refuse without `--yes` (printing exact dry-run payload and exiting `2`). Never pass `--yes` without explicit human approval for that exact plate/action.
- **Cross-platform Bambu CLI path:** Never hardcode macOS paths — run `python3 scripts/bambu_lan.py doctor --offline` first to resolve `bambu_studio_cli` and `bambu_profiles_dir`.
- **Mandatory physical extrusion check:** Before every local print (including repeats), load/purge filament and visually verify plastic flows from the nozzle. A filament sensor or planned start purge does not prove flow.

## Path A — Own Bambu Printer (Quick Commands)

```bash
# 1. Preflight check (Python, Bambu CLI, config, MQTT :8883, camera :6000)
python3 scripts/bambu_lan.py doctor
# Setup guide if config/LAN fails: references/lan-setup.md (template: printers.example.json)

# 2. Model in Claude 3D Builds (best right now) or any CAD -> check watertight + read exact mm back
python3 scripts/prep_stl.py model.stl model-clean.stl --strict

# 3. Flatten presets (inherits + include; set curr_bed_type="Textured PEI Plate" for PETG) & slice headlessly
python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json --set curr_bed_type="Textured PEI Plate"
python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json
"$BAMBU_STUDIO_CLI" --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" --load-filaments "prof/filament.json" \
  --arrange 0 --orient 0 --slice 1 --export-3mf plate.gcode.3mf --outputdir ./out model-clean.stl

# 4. Offline forensic G-code audit (MD5, temps, brim/tree traps, authoritative skip_objects identify_id)
python3 scripts/audit_3mf.py ./out/plate.gcode.3mf --printer A1 --strict

# 5. Prior-print evidence gate (for watcher folders; review every run per skills/spaghetti/SKILL.md)
python3 scripts/previous_print.py --watch-dir ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json
python3 scripts/previous_print.py --watch-dir ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json --json

# 6. Rate-limited FTPS upload + mandatory SHA-256 readback (quarantines bad uploads as .bad.bin)
python3 scripts/bambu_lan.py upload --file ./out/plate.gcode.3mf --rate-limit 131072

# 7. Dry-run first, then start ONLY after explicit operator go + live extrusion + 4-point bed/plate/filament/toolpath check
python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf
python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf --yes

# 8. Detached read-only watcher (writes previous_print.py-compatible runs/<ts>/status.json + <printer>.jpg)
python3 scripts/watch_print.py --watch-dir ./watch --printer A1 --job plate --close-layers "1-10,90%-100%"
```

## Path B — External 3D Print Farm (Project `.3mf`)

Send a scrubbed **Project `.3mf`** (locks orientation, placement, layer height, walls, infill, supports, seam, and material intent without machine-locked G-code). Never send raw `.stl` unless the farm explicitly rejects `.3mf`.

```bash
# Export unsliced Project .3mf — OMIT --slice (note: --slice 0 slices ALL plates!)
"$BAMBU_STUDIO_CLI" --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" --load-filaments "prof/filament.json" \
  --arrange 1 --orient 0 --export-3mf project.3mf --outputdir ./out model-clean.stl

# Verify geometry + settings + zero G-code, scrub local paths/metadata, print paste-ready handoff_summary
python3 scripts/farm_3mf.py ./out/project.3mf --scrub --out ./out/clean-farm.3mf --strict
```

## Path C — Camera Axis Law & `skip_objects`

- **IDs:** Always use `identify_id` from `scripts/audit_3mf.py` / `Metadata/slice_info.config` — **never** `bbox_objects[].id` from `Metadata/plate_1.json`.
- **Camera framing (both mounted `-X` left looking `+X` right):**
  - **Bambu A1:** left = `-Y` front · right = `+Y` back · closer = `-X` · farther = `+X`.
  - **Bambu P1S:** left = `+Y` rear wall · right = `-Y` front door · closer = `-X` · farther = `+X`.
- **Verify after skip:** Capture `bambu_lan.py camera --skip-frames 2 --out after.jpg` 20–30 s after resume. Full slicing, camera, and LAN traps: [references/bambu-gotchas.md](references/bambu-gotchas.md).

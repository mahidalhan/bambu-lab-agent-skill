# bambu-lab-agent-skill

Pre-print safety gates, headless Bambu Studio CLI helpers, offline `.gcode.3mf` forensic audits, and camera/spaghetti incident forensics for AI coding agents driving Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`).

Built for the gap between *"model a 3D part with an AI"* and *"come back 14 minutes later to a pile of filament spaghetti."*

## Recommended Workflow

1. **Model the part:** Use **Claude 3D Builds** (currently the strongest option for agentic 3D modeling) or any CAD tool to export an `.stl`.
2. **Sanitize & read real millimeters back:** Run `scripts/prep_stl.py` so the agent verifies watertightness, drops the mesh to `Z = 0`, and reads exact `X × Y × Z` mm dimensions back before slicing.
3. **Slice headlessly (no brittle GUI clicking):** Flatten Bambu system presets with `scripts/flatten_preset.py` (resolving both `inherits` AND `include` templates) and invoke the Bambu Studio CLI with an isolated `--datadir`.
4. **Audit `.gcode.3mf` offline:** Run `scripts/audit_3mf.py` to catch dropped heating/homing start G-code, secret brim air-gaps, weak tree supports, oversized G-code, and mismatched `skip_objects` IDs.
5. **Gate on prior print + live physical extrusion:** Follow `SKILL.md` / `skills/spaghetti/SKILL.md` (and `scripts/previous_print.py` when using a camera watcher) plus a real physical extrusion check and explicit human go-ahead before starting the print.

## Install

Works with Claude Code, Codex, Antigravity, OpenCode, Cursor, and any [Agent Skills](https://agentskills.io)-compatible agent.

### Via `skills` CLI (recommended)

```bash
# Installs the unified bambu-lab-agent-skill along with scripts/ and references/
npx skills add mahidalhan/bambu-lab-agent-skill
```

To install the standalone `spaghetti` sub-skill directly:

```bash
npx skills add mahidalhan/bambu-lab-agent-skill --full-depth
```

### Manual clone & symlink

```bash
git clone https://github.com/mahidalhan/bambu-lab-agent-skill ~/code/bambu-lab-agent-skill

# Claude Code
ln -s ~/code/bambu-lab-agent-skill ~/.claude/skills/bambu-lab-agent-skill

# Codex / Antigravity / OpenCode
ln -s ~/code/bambu-lab-agent-skill ~/.agents/skills/bambu-lab-agent-skill

# Cursor (project-level)
ln -s ~/code/bambu-lab-agent-skill .cursor/skills/bambu-lab-agent-skill
```

## Zero-Dependency CLI Gates (Python 3 stdlib only)

All four scripts run offline with bare `python3` — no virtualenvs, no external packages, no printer network access.

### 1. Inspect & sanitize an STL (`scripts/prep_stl.py`)

Checks binary or ASCII STL topology (open edges, non-manifold edges, inverted normals, signed volume), centers X/Y, grounds `Z = 0`, snaps to a power-of-two float32 grid, and prints JSON dimensions:

```bash
# Read-only dimension & watertight check
python3 scripts/prep_stl.py part.stl --check --strict

# Clean and write binary STL
python3 scripts/prep_stl.py part.stl part-clean.stl --strict
```

### 2. Flatten Bambu Studio system presets (`scripts/flatten_preset.py`)

Resolves both `"inherits"` chains **and** `"include"` template lists into flat JSON for headless slicing (preventing silent cold air-printing from dropped start G-code templates):

```bash
# Browse installed presets
python3 scripts/flatten_preset.py machine --list --filter "A1"

# Flatten machine, process, and filament presets
python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json \
  --set brim_type=outer_only --set brim_width=10 --set brim_object_gap=0 --set elefant_foot_compensation=0
python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json
```

Pass `--profiles-dir` or set `BAMBU_PROFILES_DIR` on Linux/Windows (defaults to `/Applications/BambuStudio.app/Contents/Resources/profiles/BBL` on macOS).

### 3. Headless Bambu Studio CLI slice

```bash
/Applications/BambuStudio.app/Contents/MacOS/BambuStudio \
  --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" \
  --load-filaments "prof/filament.json" \
  --arrange 0 --orient 0 --slice 1 \
  --export-3mf plate.gcode.3mf --outputdir ./out \
  part-clean.stl
```

### 4. Offline forensic `.gcode.3mf` audit (`scripts/audit_3mf.py`)

```bash
python3 scripts/audit_3mf.py ./out/plate.gcode.3mf --printer A1 --strict
```

| Failure mode caught offline | How `audit_3mf.py` catches it |
|---|---|
| Cold air-printing from dropped preset `include`s | Errors if `G28`, `M104`/`M109` (>0 °C), or `M140`/`M190` (>0 °C) is missing |
| Corrupted or hand-edited package | Verifies `Metadata/plate_1.gcode.md5` and reports archive + G-code SHA-256 |
| Skipping the wrong part via MQTT `skip_objects` | Extracts authoritative `slice_info.config` `identify_id`, cross-checks G-code labels, and warns if `plate_1.json` `bbox_objects[].id` differs |
| Secret brim air-gap | Warns when `brim_object_gap == 0` is paired with `elefant_foot_compensation > 0` |
| Collapsing hollow tree supports | Warns when tree supports have `tree_support_wall_count < 2` or `support_speed > 80 mm/s` |
| Multi-part height-range bugs | Warns when `Metadata/layer_config_ranges.xml` appears on a multi-object plate |
| ESP32 / SD stream glitches (P1S/P1P) | Warns when uncompressed `plate_1.gcode` exceeds `85 MB` |
| Unexpected scale / placement / stray supports | Reports real extruded XYZ bounds, per-feature move counts, Layer-1 per-object `E`, and enforces `--no-supports` |

### 5. Prior-print evidence gate (`scripts/previous_print.py`)

Hashes the previous job's watcher telemetry, camera images, visual notes, and the next `.gcode.3mf` so an agent cannot reuse a stale review after re-slicing or while a prior print is still running:

```bash
# 1. Capture snapshot + review template
python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json

# 2. Fill observed / learned / keep_or_change / verify_next / unresolved and set "decision": "reviewed"

# 3. Verify immediately before dispatch (must exit 0; never grants print authority)
python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json
```

## Core Safety Rules

- **No silent start:** Agents prepare, slice, audit, and present results; a human gives explicit approval for that exact plate before printing.
- **Physical extrusion check on every run:** Load or purge filament and visually confirm flow out of the nozzle. A filament sensor or planned start purge does not prove flow.
- **Every plate starts with the previous print:** Review the immediately preceding job on that exact printer — even after a clean finish — and track `what happened -> what we learned -> what stays or changes -> how to verify`.
- **Camera axis law before `skip_objects`:** Both A1 and P1S cameras mount on `-X` looking `+X`, with mirrored Y framing (A1 left = `-Y` front; P1S left = `+Y` rear wall). Full details in [references/bambu-gotchas.md](references/bambu-gotchas.md).

## Repository Layout

```text
bambu-lab-agent-skill/
├── SKILL.md                      # Unified root skill (Agent Skills spec)
├── skills/
│   └── spaghetti/
│       ├── SKILL.md              # Standalone spaghetti prevention & forensics skill
│       └── agents/openai.yaml    # Agent UI metadata
├── scripts/
│   ├── prep_stl.py               # Stdlib STL inspector & sanitizer (binary + ASCII)
│   ├── flatten_preset.py         # Bambu Studio inherits + include preset flattener
│   ├── audit_3mf.py              # Offline forensic .gcode.3mf auditor
│   └── previous_print.py         # Offline prior-print watcher evidence gate
├── references/
│   └── bambu-gotchas.md          # Generic Bambu slicing, camera, and LAN dispatch traps
├── tests/
│   └── test_scripts.py           # Offline stdlib test suite
└── LICENSE                       # MIT
```

## Run Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).

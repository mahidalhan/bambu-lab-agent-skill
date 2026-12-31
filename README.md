# bambu-lab-agent-skill

End-to-end Agent Skill and **zero-dependency Python 3 CLI** for AI coding agents driving **Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`)** or packaging vendor-safe **Project `.3mf` files for external 3D print farms** — preflight `doctor` checks, LAN Mode status & camera snapshots, STL dimension readback, headless Bambu Studio CLI slicing/export, offline `.gcode.3mf` and farm `.3mf` audits, SHA-256 FTPS uploads, `--yes`-gated MQTT control, and background print watching.

Built for the gap between *"model a 3D part with an AI"* and *"come back 14 minutes later to a pile of filament spaghetti."*

## Two End-to-End Paths

```text
Path A — Own Bambu Lab Printer
  1. Preflight & Connect    -> bambu_lan.py doctor, status, camera (LAN Only + Developer Mode)
  2. Model & Prep STL       -> Claude 3D Builds (best right now) or any CAD -> prep_stl.py (mm + watertight)
  3. Headless Slice & Audit -> flatten_preset.py (inherits + include) -> Bambu CLI (--slice 1) -> audit_3mf.py
  4. Spaghetti & Flow Gate  -> previous_print.py + live nozzle extrusion check + 4-point physical readiness
  5. Upload, Print & Watch  -> rate-limited FTPS + SHA-256 readback -> --yes gated print -> watch_print.py

Path B — External 3D Print Farm (Project .3mf, NEVER raw .stl)
  1. Model & Prep STL       -> Claude 3D Builds or any CAD -> prep_stl.py
  2. Export Project .3mf    -> flatten_preset.py -> Bambu CLI (omit --slice, lock orientation + settings)
  3. Verify & Scrub Handoff -> farm_3mf.py --scrub --out clean-farm.3mf -> send .3mf + handoff_summary
```

Zero pip dependencies for the entire core stack (`MQTT :8883`, `FTPS :990`, `TLS :6000` A1/P1S camera, X.509 cert-CN check, STL/preset/3MF/farm/watcher scripts). Only optional `--rtsp` camera capture on X1C/H2D calls `ffmpeg`.

## Install

Works with Claude Code, Codex, Antigravity, OpenCode, Cursor, and any [Agent Skills](https://agentskills.io)-compatible agent.

### Via `skills` CLI (recommended)

```bash
# Installs the unified bambu-lab-agent-skill along with scripts/, references/, agents/, and printers.example.json
npx skills add mahidalhan/bambu-lab-agent-skill
```

To also install the standalone `spaghetti` sub-skill directly:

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

## Quick Start

### 1. Run `doctor` & Connect (LAN Mode)

Enable **LAN Only Mode + Developer Mode** on the printer screen (per-model menus in [references/lan-setup.md](references/lan-setup.md)), then set env vars or copy `printers.example.json` to a local gitignored `printers.json`:

```bash
export BAMBU_IP="<printer-ip>"
export BAMBU_SERIAL="<serial>"
export BAMBU_ACCESS_CODE="<access-code>"

# Single-call preflight (checks Python, Bambu Studio CLI path, profiles dir, config, MQTT :8883, camera :6000)
python3 scripts/bambu_lan.py doctor
python3 scripts/bambu_lan.py doctor --offline              # Local slicer/config check only

# Read-only live status & camera snapshot
python3 scripts/bambu_lan.py status
python3 scripts/bambu_lan.py camera --out frame.jpg        # A1 / P1S native TLS :6000 (add --skip-frames 2 if LED wakes)
python3 scripts/bambu_lan.py camera --rtsp --out frame.jpg # X1C / H2D RTSPS :322 (uses ffmpeg)
```

### 2. Model & Sanitize STL (`scripts/prep_stl.py`)

Model your part in **Claude 3D Builds** (or any CAD tool), check watertightness, ground `Z = 0`, and read exact millimeter dimensions back before slicing:

```bash
python3 scripts/prep_stl.py part.stl part-clean.stl --strict
```

### 3. Flatten Presets & Slice Headlessly (`scripts/flatten_preset.py`)

Resolves **both** `"inherits"` chains and `"include"` template lists into flat JSON (preventing silent cold air-printing from dropped start G-code templates):

```bash
python3 scripts/flatten_preset.py machine --list --filter "A1" --json
python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json \
  --set curr_bed_type="Textured PEI Plate" \
  --set brim_type=outer_only --set brim_width=10 --set brim_object_gap=0 --set elefant_foot_compensation=0
python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json

# Slice for your own printer (--slice 1); use bambu_studio_cli path reported by `bambu_lan.py doctor`
"$BAMBU_STUDIO_CLI" --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" \
  --load-filaments "prof/filament.json" \
  --arrange 0 --orient 0 --slice 1 \
  --export-3mf plate.gcode.3mf --outputdir ./out \
  part-clean.stl
```

### 4. Audit `.gcode.3mf` Offline (`scripts/audit_3mf.py`)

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

### 5. Print-Farm Project `.3mf` Handoff (`scripts/farm_3mf.py`)

External 3D print farms need an **unsliced Project `.3mf`** (never raw `.stl`, which drops orientation and print profile, and never machine-locked `.gcode.3mf` unless the vendor explicitly asks for it). Full guide in [references/print-farm-handoff.md](references/print-farm-handoff.md):

```bash
# Export unsliced Project .3mf (OMIT --slice; in Bambu Studio CLI, --slice 0 slices ALL plates!)
"$BAMBU_STUDIO_CLI" --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" --load-filaments "prof/filament.json" \
  --arrange 1 --orient 0 --export-3mf project.3mf --outputdir ./out part-clean.stl

# Verify geometry + settings + zero G-code, scrub local paths/personal metadata, emit paste-ready handoff_summary
python3 scripts/farm_3mf.py ./out/project.3mf --scrub --out ./out/clean-farm.3mf --strict
```

### 6. Pre-Print Review, SHA-256 Upload, Gated Print & Watch

```bash
# Prior-print evidence gate (hashes watcher runs/*/status.json + next .gcode.3mf)
python3 scripts/previous_print.py --watch-dir ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json
python3 scripts/previous_print.py --watch-dir ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json --json

# Rate-limited FTPS upload + mandatory full SHA-256 readback (quarantines corrupt files as .bad.bin)
python3 scripts/bambu_lan.py upload --file ./out/plate.gcode.3mf --rate-limit 131072

# Dry-run print payload (exits 2, sends nothing until --yes is explicitly passed after human OK)
python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf
python3 scripts/bambu_lan.py print --remote-file /plate.gcode.3mf --local-file ./out/plate.gcode.3mf --yes

# Detached read-only watcher (captures runs/<ts>/status.json + <printer>.jpg for next plate's gate)
python3 scripts/watch_print.py --watch-dir ./watch --printer A1 --job plate \
  --close-layers "1-10,90%-100%" \
  --on-alert 'echo "$BAMBU_ALERT_EVENT: $BAMBU_ALERT_MESSAGE"'

# Mid-print recovery (all require --yes; skip-objects uses identify_id from audit_3mf.py)
python3 scripts/bambu_lan.py pause --yes
python3 scripts/bambu_lan.py skip-objects --ids 66 --yes
python3 scripts/bambu_lan.py resume --yes
```

## Consistent Agent CLI Contract

All seven scripts follow one predictable contract:
- **Exit `0`:** pass / ok.
- **Exit `1`:** runtime, network, or audit/verification failure (prints JSON with actionable `hint`).
- **Exit `2`:** safety-gate refusal (`--yes` missing on mutating commands, `previous_print.py` HOLD) or CLI usage error.
- **`--json`:** accepted uniformly across all scripts for machine-readable stdout.

## Core Safety Rules

- **No silent start or control:** `print`, `pause`, `resume`, `stop`, and `skip-objects` refuse without `--yes`, printing the exact dry-run JSON payload (matching printer `url_scheme`) and exiting `2`.
- **Certificate CN verification:** `bambu_lan.py` checks that the printer's TLS certificate subject Common Name equals `<serial>` so DHCP IP drift never hits the wrong printer.
- **Physical extrusion check on every run:** Load or purge filament and visually confirm flow out of the nozzle. A filament sensor or planned start purge does not prove flow.
- **Every plate starts with the previous print:** Review the immediately preceding job on that exact printer — even after a clean finish — and track `what happened -> what we learned -> what stays or changes -> how to verify`.
- **Camera axis law before `skip_objects`:** Both A1 and P1S cameras mount on `-X` looking `+X`, with mirrored Y framing (A1 left = `-Y` front; P1S left = `+Y` rear wall). Details in [references/bambu-gotchas.md](references/bambu-gotchas.md).

## Repository Layout

```text
bambu-lab-agent-skill/
├── SKILL.md                          # Unified end-to-end root skill (Agent Skills spec)
├── agents/openai.yaml                # Root skill UI metadata
├── printers.example.json             # Placeholder multi-printer config template (printers.json is gitignored)
├── skills/
│   └── spaghetti/
│       ├── SKILL.md                  # Standalone spaghetti prevention & forensics skill
│       └── agents/openai.yaml        # Sub-skill UI metadata
├── scripts/
│   ├── bambu_lan.py                  # Pure-stdlib LAN CLI (doctor, status, camera, FTPS + SHA-256, gated MQTT)
│   ├── watch_print.py                # Detached read-only print watcher + --on-alert hook
│   ├── farm_3mf.py                   # Project .3mf verifier, metadata scrubber & print-farm handoff spec
│   ├── prep_stl.py                   # Stdlib STL inspector & sanitizer (binary + ASCII)
│   ├── flatten_preset.py             # Bambu Studio inherits + include preset flattener
│   ├── audit_3mf.py                  # Offline forensic .gcode.3mf auditor
│   └── previous_print.py             # Offline prior-print watcher evidence gate
├── references/
│   ├── lan-setup.md                  # LAN Only Mode + Developer Mode onboarding (A1, P1S, X1C, H2D)
│   ├── print-farm-handoff.md         # Project .3mf vs .gcode.3mf vs .stl handoff guide
│   └── bambu-gotchas.md              # Generic Bambu slicing, camera, and LAN dispatch traps
├── tests/
│   ├── test_scripts.py               # Offline unit tests for prep_stl, flatten_preset, audit_3mf, previous_print
│   ├── test_bambu_lan.py             # Offline unit tests for bambu_lan (doctor/MQTT/DER/cam/FTPS/--yes) & watch_print
│   └── test_farm_3mf.py              # Offline unit tests for farm_3mf (geometry, scrub, leaks, gcode gate)
└── LICENSE                           # MIT
```

## Run Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).

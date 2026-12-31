# bambu-lab-agent-skill

End-to-end Agent Skill and **zero-dependency Python 3 CLI** for operating Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`) from AI coding agents — LAN Mode status & camera snapshots, STL dimension readback, headless Bambu Studio CLI slicing, offline `.gcode.3mf` forensic audits, SHA-256 FTPS uploads, `--yes`-gated MQTT printing, and background print watching.

Built for the gap between *"model a 3D part with an AI"* and *"come back 14 minutes later to a pile of filament spaghetti."*

## The 5-Stage End-to-End Stack

```text
1. Setup & Connect        -> LAN Mode + Developer Mode, live MQTT status, live camera (bambu_lan.py)
2. Model & Prep STL       -> Claude 3D Builds (best right now) or any CAD -> watertight + mm readback (prep_stl.py)
3. Headless Slice & Audit -> flatten_preset.py (inherits + include) -> Bambu Studio CLI -> audit_3mf.py
4. Spaghetti & Flow Gate  -> previous_print.py + live nozzle extrusion check + 4-point physical readiness
5. Upload, Print & Watch  -> rate-limited FTPS + SHA-256 readback -> --yes gated print -> watch_print.py
```

Zero pip dependencies for the entire core stack (`MQTT :8883`, `FTPS :990`, `TLS :6000` A1/P1S camera, X.509 cert-CN check, STL/preset/3MF/watcher scripts). Only optional `--rtsp` camera capture on X1C/H2D calls `ffmpeg`.

## Install

Works with Claude Code, Codex, Antigravity, OpenCode, Cursor, and any [Agent Skills](https://agentskills.io)-compatible agent.

### Via `skills` CLI (recommended)

```bash
# Installs the unified bambu-lab-agent-skill along with scripts/, references/, and printers.example.json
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

### 1. Connect to your printer (LAN Mode)

Enable **LAN Only Mode + Developer Mode** on the printer screen (step-by-step per model in [references/lan-setup.md](references/lan-setup.md)), then set env vars or copy `printers.example.json` to a local gitignored `printers.json`:

```bash
export BAMBU_IP="<printer-ip>"
export BAMBU_SERIAL="<serial>"
export BAMBU_ACCESS_CODE="<access-code>"

# Read-only smoke test: live MQTT telemetry + camera JPEG
python3 scripts/bambu_lan.py status
python3 scripts/bambu_lan.py camera --out frame.jpg        # A1 / P1S native TLS :6000
python3 scripts/bambu_lan.py camera --rtsp --out frame.jpg # X1C / H2D RTSPS :322 (uses ffmpeg)
```

### 2. Model & sanitize the STL (`scripts/prep_stl.py`)

Model your part in **Claude 3D Builds** (or any CAD tool), then check watertightness, ground `Z = 0`, and read real millimeter dimensions back before slicing:

```bash
python3 scripts/prep_stl.py part.stl part-clean.stl --strict
```

### 3. Flatten presets & slice headlessly (`scripts/flatten_preset.py`)

Resolves **both** `"inherits"` chains and `"include"` template lists into flat JSON for headless slicing (preventing silent cold air-printing from dropped start G-code templates):

```bash
python3 scripts/flatten_preset.py machine --list --filter "A1"
python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json \
  --set brim_type=outer_only --set brim_width=10 --set brim_object_gap=0 --set elefant_foot_compensation=0
python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json

/Applications/BambuStudio.app/Contents/MacOS/BambuStudio \
  --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" \
  --load-filaments "prof/filament.json" \
  --arrange 0 --orient 0 --slice 1 \
  --export-3mf plate.gcode.3mf --outputdir ./out \
  part-clean.stl
```

### 4. Audit `.gcode.3mf` offline (`scripts/audit_3mf.py`)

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

### 5. Pre-print review, SHA-256 upload, gated print & background watch

```bash
# Prior-print evidence gate (hashes watcher runs/*/status.json + next .gcode.3mf)
python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf > review.json
python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate ./out/plate.gcode.3mf --check review.json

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

## Core Safety Rules

- **No silent start or control:** `print`, `pause`, `resume`, `stop`, and `skip-objects` all refuse to send without `--yes`, printing a dry-run JSON payload and exiting `2`.
- **Certificate CN verification:** `bambu_lan.py` checks that the printer's TLS certificate subject Common Name equals `<serial>` so DHCP IP drift never hits the wrong printer.
- **Physical extrusion check on every run:** Load or purge filament and visually confirm flow out of the nozzle. A filament sensor or planned start purge does not prove flow.
- **Every plate starts with the previous print:** Review the immediately preceding job on that exact printer — even after a clean finish — and track `what happened -> what we learned -> what stays or changes -> how to verify`.
- **Camera axis law before `skip_objects`:** Both A1 and P1S cameras mount on `-X` looking `+X`, with mirrored Y framing (A1 left = `-Y` front; P1S left = `+Y` rear wall). Details in [references/bambu-gotchas.md](references/bambu-gotchas.md).

## Repository Layout

```text
bambu-lab-agent-skill/
├── SKILL.md                      # Unified end-to-end root skill (Agent Skills spec)
├── printers.example.json         # Placeholder multi-printer config template (printers.json is gitignored)
├── skills/
│   └── spaghetti/
│       ├── SKILL.md              # Standalone spaghetti prevention & forensics skill
│       └── agents/openai.yaml    # Agent UI metadata
├── scripts/
│   ├── bambu_lan.py              # Pure-stdlib LAN CLI (MQTT :8883, FTPS :990 + SHA-256, TLS :6000 cam)
│   ├── watch_print.py            # Detached read-only print watcher + --on-alert hook
│   ├── prep_stl.py               # Stdlib STL inspector & sanitizer (binary + ASCII)
│   ├── flatten_preset.py         # Bambu Studio inherits + include preset flattener
│   ├── audit_3mf.py              # Offline forensic .gcode.3mf auditor
│   └── previous_print.py         # Offline prior-print watcher evidence gate
├── references/
│   ├── lan-setup.md              # LAN Only Mode + Developer Mode onboarding (A1, P1S, X1C, H2D)
│   └── bambu-gotchas.md          # Generic Bambu slicing, camera, and LAN dispatch traps
├── tests/
│   ├── test_scripts.py           # Offline unit tests for prep_stl, flatten_preset, audit_3mf, previous_print
│   └── test_bambu_lan.py         # Offline unit tests for bambu_lan (MQTT/DER/cam/FTPS/--yes) & watch_print
└── LICENSE                       # MIT
```

## Run Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).

# Bambu Lab Headless Slicing, Monitoring & Dispatch Gotchas

Battle-tested operational rules for Bambu Lab printers (`A1`, `P1S`, `X1C`, `H2D`) driven by agents or headless scripts.

---

## 1. The Preset `include` Trap (Cold Air-Printing)

Bambu Studio system JSON profiles use **both** `"inherits"` (parent chain) **and** `"include"` (mixin template lists). If an agent manually flattens only `"inherits"` for headless CLI `--load-settings`, it silently drops `"include"` blocks — often losing start G-code homing (`G28`) and nozzle/bed heating (`M104`/`M109`/`M140`/`M190`), causing the printer to move cold through thin air.

- **Fix:** Always resolve presets with `scripts/flatten_preset.py` and verify `has_g28`, `nozzle_temps_c`, and `bed_temps_c` with `scripts/audit_3mf.py` before upload.
- **Isolation:** Always pass `--datadir <temp_dir>` to headless `BambuStudio` so the CLI never touches your GUI app state or stored printer credentials.

## 2. Missing `printer_model_id` in Headless Packaging

On macOS, headless Bambu Studio CLI exports can omit `printer_model_id` inside `Metadata/slice_info.config`. `scripts/audit_3mf.py` flags this automatically so you can verify machine-ID metadata before sending a plate to the printer.

## 3. Authoritative `skip_objects` IDs (`identify_id` vs `bbox_objects[].id`)

Never send `bbox_objects[].id` from `Metadata/plate_1.json` to Bambu MQTT `skip_objects` — those IDs frequently differ from the firmware's object skip IDs and will skip the **wrong part** on a multi-object plate.

- **Rule:** Always read `<object identify_id="..." name="..."/>` from `Metadata/slice_info.config` **and** cross-check `; start printing object, unique label id: <ID>` in `Metadata/plate_1.gcode` (`scripts/audit_3mf.py` extracts and verifies both automatically).
- **Skip layer-delay quirk:** Bambu firmware applies a skip at the next object/layer boundary. After issuing `skip_objects` and resuming, capture a live camera frame 20–30 seconds later (and on the next layer) to confirm the skipped object stopped growing and no carried filament snagged surviving parts.

## 4. Bambu A1 & P1S Camera Axis Coordinate Law

Both the A1 and P1S cameras sit on the **`-X` (left) side looking toward `+X` (right)**, but their Y-axis framing is mirrored between the open bed-slinger gantry and the enclosed chamber:

| Printer | Camera mount | Left of photo | Right of photo | Closer to camera | Farther from camera |
|---|---|---|---|---|---|
| **Bambu A1** | Left (`-X`) gantry looking `+X` | `-Y` (front of bed) | `+Y` (back of bed) | `-X` (left of bed) | `+X` (right of bed) |
| **Bambu P1S** | Left (`-X`) wall looking `+X` | `+Y` (rear wall / chute) | `-Y` (front glass door) | `-X` (left of bed) | `+X` (right of bed) |

Always map a failing part from camera coordinates to `(X, Y)` bed coordinates using this table before choosing an object to skip.

## 5. The Secret Brim Air-Gap (`brim_object_gap = 0` + `elefant_foot_compensation > 0`)

Setting `brim_object_gap: 0` is meant to weld a brim directly to the part perimeter on Layer 1. However, if `elefant_foot_compensation` is left at a positive default (e.g. `0.15 mm`), Bambu Studio shrinks the Layer-1 outer wall inward *after* generating the brim — silently creating an invisible air gap between the brim and the part!

- **Fix:** Whenever a tall or narrow part needs a truly welded brim (`brim_object_gap: 0`), lock `elefant_foot_compensation: 0` as well (`scripts/audit_3mf.py` flags this mismatch automatically).

## 6. Tall / Narrow Parts on a Bed-Slinger (Bambu A1 Anti-Tip Baseline)

Moving Y-beds amplify tipping torque as Z height rises. For tall or narrow parts on a bed-slinger:

- **Welded outer brim:** `brim_type: outer_only`, `brim_width: 10`, `brim_object_gap: 0`, `elefant_foot_compensation: 0` (trim cleanly with a deburring tool afterward).
- **Clear curled overhangs:** `z_hop: 0.4`, `z_hop_types: Spiral Lift`.
- **Calm bed motion:** Keep `travel_acceleration` and `default_acceleration` moderate (e.g. `3000 mm/s²`, `outer_wall_acceleration: 2000 mm/s²`, `travel_speed: 180 mm/s`).
- **Align the wider base axis along Y** (the bed's acceleration direction) to resist fore-aft tipping.
- **Avoid PETG-on-PETG rafts:** PETG bonds tightly to itself and scars bottom surfaces.
- **Power-cut release:** Textured PEI self-releases cooled PETG/PLA; once a power drop cools the bed, reheating will not re-bond a detached part. Put long-running printers on a UPS where possible.

## 7. Multi-Part Plates & `layer_config_ranges.xml`

Avoid variable height-range modifiers (`Metadata/layer_config_ranges.xml`) on tall multi-object plates — mismatched ranges can produce hollow support bases or unsynced micro-layers. Prefer one uniform global `layer_height` across instanced objects. `scripts/audit_3mf.py` flags `layer_config_ranges.xml` on multi-object plates.

## 8. Double-Wall Slow Tree Supports

Default single-wall hollow tree supports printed at high speed can buckle or string chordally mid-print, triggering mid-air spaghetti:

- Set `tree_support_wall_count: 2` (rigid double-wall trunks).
- Cap `support_speed <= 60 mm/s` and `support_interface_speed <= 50 mm/s` for tall or PETG tree supports.
- Prefer manual build-plate-only support enforcers (`tree(manual)` + `support_on_build_plate_only: 1`) over automatic trees that climb into small self-bridging slots or holes.

## 9. Solo-Part Heat Soak vs Batch Plate Cooling

Never blindly copy a multi-part batch cooling profile onto a single solo tall part. A 6-part plate gives each layer plenty of natural cool-down time; a solo part returns to the same hot spot seconds later, causing curling and nozzle catches.

- Raise `slow_down_layer_time` (e.g. `>= 22 s`), keep minimum layer cooling adequate, and give solo tree bases a dense brimmed pad (`support_base_pattern_spacing: 0.8`, `tree_support_auto_brim: 0`, `tree_support_brim_width: 8`).

## 10. ESP32 G-Code Size Cap & SD Card Hygiene (P1S / P1P)

Very large uncompressed G-code files (`> 85 MB`) on stock microSD cards can trigger mid-print stream glitches or layer jumps on ESP32-based printers.

- Keep uncompressed `plate_1.gcode` under ~`85 MB` (`scripts/audit_3mf.py` warns above this threshold).
- Use a branded High-Endurance FAT32 microSD card and clear stale large files from `/cache/`.
- If one object fails early (`< Layer 30`), cancelling and restarting clean is safer than relying on `skip_objects` across a long overnight plate.

## 11. Safe LAN Upload & Single-Shot Dispatch Discipline

When automating LAN transfers (implicit FTPS on port `990` and MQTT/TLS on port `8883` to `<printer-ip>` with `<serial>` and `<access-code>`):

- **Never overwrite an existing remote filename:** Upload to a unique filename so an active or cached job is never clobbered.
- **Full FTPS SHA-256 readback:** Download the uploaded `.gcode.3mf` back and verify its SHA-256 matches the local audited file before sending `project_file`. On flaky Wi-Fi/SD cards, throttle FTPS writes to `4–8 KiB` chunks (~`80–128 KB/s`), quarantine any mismatched remote file under a non-printable suffix, and re-upload under a fresh filename.
- **Single-shot idempotent start:** Record `start_attempted` locally before issuing the start command once. Never auto-retry after a network timeout; query live printer status instead.
- **Physical extrusion & 4-point readiness:** Confirm live nozzle extrusion plus `bed_clear_now`, `filament_loaded`, `build_plate_fitted`, and `toolpaths_reviewed` freshly before every run. Send `timelapse: false` unless explicitly requested.

# External 3D Print-Farm Handoff (Project `.3mf` vs `.gcode.3mf` vs `.stl`)

When sending parts to an outside 3D print farm, **send a scrubbed Project `.3mf`** — never a raw `.stl` unless the vendor explicitly rejects `.3mf`.

---

## 1. Which File Format to Send

| Format | What it locks | When to send it |
|---|---|---|
| **Project `.3mf`** *(Default for print farms)* | Exact part orientation, bed placement, units (mm), layer height, wall loops, infill pattern/density, supports, seam position, brim, and material/bed intent — **without** machine-locked G-code. | **Default for every external print farm.** The vendor opens it in Bambu Studio / OrcaSlicer, keeps your orientation and profile intact, and re-slices cleanly for their exact machine, nozzle, and filament spool. |
| **Sliced `.gcode.3mf`** | Everything above **plus** compiled nozzle G-code locked to one exact printer model, nozzle diameter, bed plate, and filament profile. | **Only** if the vendor runs the exact same Bambu Lab model, nozzle, and build plate AND explicitly asks for pre-sliced G-code. |
| **Raw `.stl`** | Unscaled triangle soup only — **drops** orientation, units, wall loops, infill, supports, brim, and seam. | **Avoid for print-farm handoff.** Farms frequently auto-orient `.stl` files upside-down or pick weak infill/orientation. Only send if the vendor explicitly requires `.stl` (and attach a clear orientation screenshot). |

---

## 2. Export an Unsliced Project `.3mf` Headlessly

Two critical Bambu Studio CLI rules (verified empirically on Bambu Studio 2.x):

1. **Omit `--slice` completely** to export an unsliced Project `.3mf`. (Do **not** pass `--slice 0` — in Bambu Studio CLI, `--slice 0` means *"slice ALL plates"*!)
2. **Set `curr_bed_type="Textured PEI Plate"`** when using PETG (default flattened profiles inherit `Cool Plate`, which Bambu Studio rejects for PETG).

```bash
# 1. Inspect & sanitize input STL (checks watertightness, grounds Z=0, reports exact mm)
python3 scripts/prep_stl.py model.stl model-clean.stl --strict

# 2. Flatten presets (resolving inherits + include) with your intended farm settings
python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json \
  --set curr_bed_type="Textured PEI Plate" \
  --set layer_height=0.20 \
  --set wall_loops=4 \
  --set sparse_infill_density=25% \
  --set enable_support=0
python3 scripts/flatten_preset.py filament "Generic PETG @BBL A1" prof/filament.json

# 3. Export unsliced Project .3mf (NOTE: omit --slice!)
#    Use the BambuStudio binary path reported by `python3 scripts/bambu_lan.py doctor --offline`
"$BAMBU_STUDIO_CLI" \
  --datadir ./out/data \
  --load-settings "prof/machine.json;prof/process.json" \
  --load-filaments "prof/filament.json" \
  --arrange 1 --orient 0 \
  --export-3mf project.3mf --outputdir ./out \
  model-clean.stl
```

---

## 3. Verify, Scrub Metadata & Generate the Vendor Spec

Before emailing or uploading a Project `.3mf` to a print farm, run `scripts/farm_3mf.py` to verify geometry, transforms, embedded settings, absence of accidental G-code, and scrub any local paths or personal designer metadata:

```bash
# Verify and write a vendor-safe scrubbed Project .3mf + paste-ready handoff_summary
python3 scripts/farm_3mf.py ./out/project.3mf --scrub --out ./out/clean-farm.3mf --strict
```

If you only have a GUI-saved `.gcode.3mf` and want to strip embedded G-code + scrub personal metadata into a clean Project `.3mf` in one step:

```bash
python3 scripts/farm_3mf.py ./out/plate.gcode.3mf --scrub --strip-gcode --out ./out/clean-farm.3mf --strict
```

---

## 4. Mandatory Vendor Pre-Print Gate

Include the `handoff_summary` output from `farm_3mf.py` alongside `clean-farm.3mf` and require three explicit confirmations from the print farm **before** they hit Print:

1. **Nozzle & material confirmation** (e.g. `0.4 mm` nozzle, exact filament polymer and brand/grade).
2. **Orientation preserved** (confirm they did not auto-orient or flip the part).
3. **Slicer preview screenshot** sent back to you showing layer height, orientation, brim, and supports before starting the print.

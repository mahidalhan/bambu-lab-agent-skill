---
name: spaghetti
description: Prevent FDM spaghetti and investigate every reported or confirmed print detachment, support collapse, nozzle catch or uncontrolled extrusion. Use before every FDM print, repeat, retry or next batch on each printer, even after a clean finish. Use for watcher handoffs, near misses and incident review. Excludes software spaghetti and food.
license: MIT
---

# Prevent Repeat FDM Failures

Target zero spaghetti incidents. For each incident provide the earliest supported failure mechanism, a practical preventive fix, and a test that could disprove the diagnosis. Keep the physical cause open when evidence runs out.

*(Note: Relative links below point to the repository's top-level `scripts/` and `references/` directories. Install the root `bambu-lab-agent-skill` package — or keep `scripts/` and `references/` alongside this skill — when invoking the offline CLI checks.)*

## Before Every New Print

Review the immediately preceding job **on that printer**, even when it finished normally, and the most recent comparable setup when different. Repeat per plate, including back-to-back runs. Do this before choosing the next settings and refresh against the final slice immediately before dispatch. A resume of the same job stays under the existing incident procedure.

1. **Match real job history:** Match the live job history to the actual dispatch, printer, material, revision, orientation, layout, and object IDs. Find the relevant watcher folder from the job records. Read its final status, visual notes, and incident or rescue records. Compare camera images around each warning and completion. Trace skipped objects even if the job later reached 100%. Make any dark camera, unfinished job, missing history, or unknown physical outcome explicit. Never borrow a different job's success.
2. **Record the 4-part chain:** Document **what happened -> what we learned -> what stays or changes -> how to verify**. Separate observed defects, possible causes, near misses, blind spots, and unresolved physical checks. Carry successful settings forward when appropriate. Compare the vulnerable location with the actual next toolpaths, including plate position, first layer, support, and bridge direction. Prefer the smallest supported correction. Never silently change a locked part, material, or process. Tie each unresolved issue to an action and verification point, including the pass condition and escalation trigger.
3. **Run the offline evidence gate:**
   - Before slicing, verify mesh dimensions and watertightness with [scripts/prep_stl.py](../../scripts/prep_stl.py) and flatten Bambu presets with [scripts/flatten_preset.py](../../scripts/flatten_preset.py).
   - After slicing, audit the `.gcode.3mf` offline with [scripts/audit_3mf.py](../../scripts/audit_3mf.py) to catch dropped start G-code, secret brim gaps, weak tree supports, or mismatched object IDs.
   - For watcher folders with `runs/*/status.json`, run [scripts/previous_print.py](../../scripts/previous_print.py) from the job workspace. Supply `--watch DIR --printer A1_OR_P1S --job PREVIOUS_JOB --plate NEXT_3MF` and repeat `--extra PATH` for outside-job reports or matching rescue telemetry. Save the JSON output in the new job folder. Read the evidence, complete the five text fields (`observed`, `learned`, `keep_or_change`, `verify_next`, `unresolved`), and set `decision` to `"reviewed"` only when the prior outcome and relevant corrective actions are accounted for. Rerun with the same inputs and `--check SAVED_JSON` immediately before dispatch. Require exit `0` from `--check`, never from the initial snapshot command. Any change to the evidence, job, or slice invalidates the snapshot and requires a fresh review. For missing history, a first run, or another watcher format, document the gap and run the equivalent review with available records, live status, and physical evidence. Never fabricate a pass.
4. **Hold until complete:** Keep the next print on hold while the prior job runs or the review is incomplete. Carry the review into the next job's `REVIEW.md` and highlight only material changes or unresolved risks to the operator. This review supplies no permission to print or control a printer. Keep physical readiness, print authorization, quality acceptance, and pause-only monitoring policies separate.
5. **Physical extrusion check (every run, including repeats):** Before each run on each printer, load or purge filament and visually verify that plastic really extrudes from the nozzle. A check the operator already saw for this exact run counts. Record it, clear the loose purge material, and confirm the bed is clear and ready. A filament sensor or a planned start purge does not prove flow.

## During Monitoring

- Follow the current job's `REVIEW.md` and permissions first. Never delay urgent alerts or a permitted pause for analysis. Keep coverage of other jobs independent. This skill grants no control, restart, skip, cancel, heater change, external message, or new automation. Respect report-only runs and use background reads only.
- Compare fresh camera frames for the same job against its last stable state. Look for growing raised deposits, repeated head contact, rocking, edge lift, or moving support feet. Check `layer_num` against `mc_remaining_time`: if remaining time drops faster than layers advance, alert and pause immediately.
- Report credible developing risks promptly through the authorized channel. An early warning alone never meets the pause criterion. Account for intentional skips, occlusion, stale frames, and previous jobs.
- After containment or an operator report, investigate once per incident. Reopen for meaningful new evidence. Preserve original frames, telemetry, package identity, and timestamps. If footage is missing, name the gap and the next observation that could resolve it.

## Reconstruct the Sequence

1. Identify printer, actual spool if known, part revision, object `identify_id` (from `Metadata/slice_info.config`, never `plate_1.json` `bbox_objects[].id`), and plate position from the dispatched file. Confirm camera perspective (see [references/bambu-gotchas.md](../../references/bambu-gotchas.md)). Separate slicer preset from physically loaded material.
2. Examine the last stable view, first abnormality, first movement, and aftermath. Use onboard footage when available, align frames with telemetry, and state timing uncertainty. Check whether deposits travel with the print head or stay on the part. Compare the shell, support feet, and stationary bed references. Color alone cannot prove residue composition or overheating.
3. Inspect actual first-layer Brim and Support paths by position. Compare nearby layer features, travel moves, extrusion, temperature, fan speed, and print order to unaffected objects. Distinguish programmed G-code paths from measured motion and bed adhesion. Check for competing causes including an earlier corner lift, collapsed support, nozzle buildup, curling, and interrupted extrusion.
4. Explain the chain in plain language. Separate observation, leading inference, alternative explanations, and missing evidence. Explain why extrusion went into air and what most likely caused the initial loss of position. Include a decisive frame or reference and the action actually verified.

## Fix and Verify

- Recommend the smallest corrective action tied to the earliest evidence. Check printer and filament manufacturer guidance. Avoid unrelated simultaneous edits. Give one controlled comparison with held constants, pass criteria through the failure window and to completion, and a fallback if it fails. Record the outcome in your incident log (`MISTAKES.md` / `FIXES.md`).
- A pause or `skip_objects` command is containment, not a fix. Require physical print evidence before marking a preventive fix verified.
- Before repeating a failed setup, review the incident, verify bed/filament preparation, and inspect sliced toolpaths at the vulnerable location. Track `affected objects / objects started` and `affected plates / plates started` per comparable setup. Count rescued plates as incidents and record near misses separately. Report sample size and unresolved risks even during a clean streak. Never promise zero failure probability.

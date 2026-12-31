#!/usr/bin/env python3
"""Offline prior-print evidence gate for Bambu Lab printers.

Zero printer or network access. Standard library only.
Exit 0 means the prior-print review is recorded and matches the exact current
evidence and next .gcode.3mf slice — it never grants print authorization.

Expected watcher folder layout:
  <watch>/runs/<timestamp>/status.json        # {"<printer>": {"subtask_name": ..., "gcode_state": ..., ...}}
  <watch>/runs/<timestamp>/visual.md          # non-empty visual assessment of final capture
  <watch>/runs/<timestamp>/<printer>.jpg      # optional camera frame
  <watch>/runs/<timestamp>/incident.md        # optional incident report

Workflow:
  1. Snapshot prior evidence and next slice:
       python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate next.gcode.3mf > review.json
  2. Inspect the evidence, complete the 5 text fields, and set "decision": "reviewed".
  3. Re-run immediately before dispatch to prove nothing changed:
       python3 scripts/previous_print.py --watch ./watch --printer A1 --job prev_job --plate next.gcode.3mf --check review.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET


def digest(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def _printer_matches(actual_model: str, printer: str) -> bool:
    act = actual_model.strip().lower()
    req = printer.strip().lower()
    return act in (req, f"bambu lab {req}") or req == f"bambu lab {act}"


def _lookup_printer_row(status_doc: dict, printer: str) -> tuple[str | None, dict | None]:
    """Find printer entry in status.json case-insensitively (with single-entry model fallback)."""
    if printer in status_doc and isinstance(status_doc[printer], dict):
        return printer, status_doc[printer]
    low = printer.strip().lower()
    for key, val in status_doc.items():
        if isinstance(val, dict) and key.strip().lower() == low:
            return key, val
    # Fallback for env-only watch_print.py runs keyed under "printer" when model matches
    dict_items = [(k, v) for k, v in status_doc.items() if isinstance(v, dict)]
    if len(dict_items) == 1:
        k, v = dict_items[0]
        model = str(v.get("model") or "").strip().lower()
        if model and model in (low, f"bambu lab {low}"):
            return k, v
        if k.strip().lower() == "printer":
            return k, v
    return None, None


def inspect(
    watch: Path,
    printer: str,
    job: str,
    plate: Path,
    extras: Iterable[Path] = (),
) -> dict:
    with zipfile.ZipFile(plate) as archive:
        settings = json.loads(archive.read("Metadata/project_settings.config"))
        if not _printer_matches(str(settings["printer_model"]), printer):
            raise ValueError(
                f"Wrong target printer: archive has {settings['printer_model']!r}, expected {printer!r}"
            )
        gcode_bytes = archive.read("Metadata/plate_1.gcode")
        objects = ET.fromstring(archive.read("Metadata/slice_info.config")).findall(".//object")
        ids = [obj.get("identify_id") for obj in objects]
        if not ids or len(set(ids)) != len(ids) or any(not oid for oid in ids):
            raise ValueError("No unique plate object IDs in Metadata/slice_info.config")

    evidence = {}
    incidents = []
    skipped = set()
    gaps = []
    latest = None
    count = 0

    for status in sorted((watch / "runs").glob("*/status.json")):
        status_doc = json.loads(status.read_text(encoding="utf-8"))
        matched_key, row = _lookup_printer_row(status_doc, printer)
        if not row or matched_key is None:
            continue
        folder = status.parent
        if (row.get("subtask_name") or row.get("expected")) != job:
            latest = None
            continue
        if latest is None and count:
            raise ValueError("Job name reused across jobs. Separate the runs first.")
        count += 1
        latest = (folder, row)
        evidence[str(status)] = digest(status)
        skipped.update(row.get("s_obj") or [])
        jpg_candidates = [folder / f"{matched_key}.jpg", folder / f"{printer}.jpg"]
        jpg_file = next((p for p in jpg_candidates if p.is_file()), None)
        for name in ("assessment.json", "visual.md", "incident.md"):
            item = folder / name
            if item.is_file():
                evidence[str(item)] = digest(item)
                if name == "incident.md":
                    incidents.append(str(item))
        if jpg_file is not None:
            evidence[str(jpg_file)] = digest(jpg_file)
        if not row.get("camera_ok") or jpg_file is None:
            gaps.append(folder.name)

    if latest is None:
        raise ValueError("No matching latest job for this printer. Check the live job and watcher path.")

    folder, last = latest
    extras_list = list(extras)
    for extra in extras_list:
        evidence[str(extra)] = digest(extra)
        if extra.suffix == ".json":
            data = json.loads(extra.read_text(encoding="utf-8"))
            if data.get("subtask_name") != job:
                raise ValueError("Wrong job in supplemental telemetry")
            skipped.update(data.get("s_obj") or [])

    state = last.get("gcode_state")
    holds = []
    if state not in {"FINISH", "FAILED", "CANCELLED", "CANCELED"} or last.get("subtask_name") != job:
        holds.append("Previous job still active or terminal state unverified")
    if state == "FINISH" and (
        last.get("mc_percent") != 100
        or not last.get("total_layer_num")
        or last.get("layer_num") != last.get("total_layer_num")
    ):
        holds.append("Completion counters disagree")
    if not (folder / "visual.md").is_file() or not (folder / "visual.md").read_text(encoding="utf-8").strip():
        holds.append("No final visual assessment for this capture")

    return dict(
        printer=printer,
        previous_job=job,
        state=state,
        latest=folder.name,
        layer=last.get("layer_num"),
        captures=count,
        camera_gaps=gaps,
        incident_notes_to_check=incidents,
        reported_skip_ids=sorted(skipped),
        supplemental=[str(extra) for extra in extras_list],
        evidence_sha256=hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(),
        next_plate_sha256=digest(plate),
        next_gcode_sha256=hashlib.sha256(gcode_bytes).hexdigest(),
        next_ids=ids,
        holds=holds,
    )


def check(snapshot: dict, review: dict) -> list[str]:
    if snapshot["holds"]:
        return snapshot["holds"]
    if review.get("snapshot") != snapshot:
        return ["Review is absent or stale. Refresh the evidence and compare the exact plate."]
    missing = [
        key
        for key in ("observed", "learned", "keep_or_change", "verify_next", "unresolved")
        if not isinstance(review.get(key), str) or not review[key].strip()
    ]
    if missing:
        return ["Missing review fields: " + ", ".join(missing)]
    if review.get("decision") != "reviewed":
        return ["Review still on hold"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline prior-print evidence gate for Bambu Lab printers.")
    parser.add_argument(
        "--watch",
        "--watch-dir",
        dest="watch",
        type=Path,
        required=True,
        help="Watcher directory containing runs/*/status.json.",
    )
    parser.add_argument("--printer", required=True, help="Printer key/model (case-insensitive, e.g. A1, p1s, X1C, H2D).")
    parser.add_argument("--job", required=True, help="Exact subtask_name of the previous job.")
    parser.add_argument("--plate", type=Path, required=True, help="Path to the next .gcode.3mf plate.")
    parser.add_argument("--extra", type=Path, action="append", default=[], help="Supplemental report or telemetry file.")
    parser.add_argument("--check", type=Path, help="Verify a completed review JSON against current evidence and slice.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output (for --check as well as snapshot output).")
    args = parser.parse_args(argv)

    snapshot = inspect(
        args.watch.resolve(),
        args.printer,
        args.job,
        args.plate.resolve(),
        [extra.resolve() for extra in args.extra],
    )
    if args.check:
        reasons = check(snapshot, json.loads(args.check.read_text(encoding="utf-8")))
        ok = not reasons
        msg = "HOLD — " + " / ".join(reasons) if reasons else "Review recorded. No print authority."
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": ok,
                        "decision": "reviewed" if ok else "hold",
                        "reasons": reasons,
                        "message": msg,
                        "hint": (
                            None
                            if ok
                            else "Inspect prior watcher evidence, update the 5 review fields + decision='reviewed', and re-run --check."
                        ),
                    },
                    indent=2,
                )
            )
        else:
            print(msg)
        return 0 if ok else 2

    template = dict(
        snapshot=snapshot,
        observed="",
        learned="",
        keep_or_change="",
        verify_next="",
        unresolved="",
        decision="hold",
    )
    print(json.dumps(template, indent=2))
    return 2 if snapshot["holds"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError, json.JSONDecodeError) as exc:
        if "--json" in sys.argv:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "decision": "error",
                        "error": str(exc),
                        "hint": "Check --watch-dir, --printer, --job, and --plate paths (see skills/spaghetti/SKILL.md).",
                    },
                    indent=2,
                )
            )
        else:
            print("HOLD — " + str(exc), file=sys.stderr)
        sys.exit(1)

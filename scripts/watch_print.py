#!/usr/bin/env python3
"""Detached read-only print watcher for Bambu Lab printers (pure stdlib).

Never controls, pauses, skips, or cancels the printer.
Polls live MQTT status and grabs camera snapshots into:
  <watch-dir>/runs/<YYYYMMDD-HHMMSS>/status.json
  <watch-dir>/runs/<YYYYMMDD-HHMMSS>/<printer>.jpg
  <watch-dir>/watch.log

This directory layout feeds directly into scripts/previous_print.py for the next
plate's prior-print evidence gate.

Usage:
  python3 scripts/watch_print.py --watch-dir ./watch --printer A1
  python3 scripts/watch_print.py --watch-dir ./watch --printer A1 --job my_plate \\
      --close-layers "1-10,45-60,90%-100%" --on-alert 'echo "$BAMBU_ALERT_EVENT: $BAMBU_ALERT_MESSAGE"'
  python3 scripts/watch_print.py --watch-dir ./watch --printer A1 --once
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import bambu_lan


def parse_layer_ranges(spec: str, total_layers: int) -> Set[int]:
    """Parse layer bands like '1-10,30-38,90%-100%' into concrete 1-indexed layer numbers."""
    layers: Set[int] = set()
    if not spec.strip():
        return layers

    def resolve_bound(token: str) -> int:
        tok = token.strip()
        if tok.endswith("%"):
            pct = float(tok[:-1])
            if total_layers <= 0:
                return 0
            return max(1, min(total_layers, round(total_layers * pct / 100.0)))
        return max(1, int(tok))

    for item in spec.split(","):
        part = item.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = resolve_bound(lo_s), resolve_bound(hi_s)
            if lo > 0 and hi > 0:
                if lo > hi:
                    lo, hi = hi, lo
                layers.update(range(lo, hi + 1))
        else:
            val = resolve_bound(part)
            if val > 0:
                layers.add(val)
    return layers


class WatchTracker:
    """Stateful alert evaluator for consecutive telemetry samples."""

    def __init__(self, expected_job: Optional[str] = None, total_layers: int = 0):
        self.expected_job = expected_job
        self.total_layers = total_layers
        self.in_bad_state = False
        self.consecutive_misses = 0
        self.last_layer: Optional[int] = None
        self.last_remaining_min: Optional[int] = None
        self.frozen_drops = 0

    def evaluate_sample(self, sample: Dict[str, Any]) -> Tuple[List[Tuple[str, str]], bool]:
        """Return ([(event, message), ...], should_stop)."""
        events: List[Tuple[str, str]] = []
        self.consecutive_misses = 0

        subtask = sample.get("subtask_name")
        if self.expected_job and subtask and subtask != self.expected_job:
            events.append(("job_changed", f"Printer switched job from {self.expected_job!r} to {subtask!r}"))
            return events, True

        state = str(sample.get("gcode_state") or "")
        layer = int(sample.get("layer_num") or 0)
        total = int(sample.get("total_layer_num") or self.total_layers or 0)
        pct = sample.get("mc_percent")
        rem = sample.get("mc_remaining_time")
        err = sample.get("print_error")
        hms = sample.get("hms") or []

        bad = bool(err) or bool(hms) or state in ("PAUSE", "PAUSED", "FAILED")

        if state == "FINISH":
            clean = (not bad) and pct == 100 and (total == 0 or layer == total)
            if clean:
                events.append(("finish", f"Print finished cleanly at layer {layer}/{total or '?'} (100%)."))
            else:
                events.append(("early_stop", f"Print ended early in FINISH state at layer {layer}/{total or '?'} ({pct}%)."))
            return events, True

        if state == "FAILED":
            events.append(("failed", f"Print FAILED at layer {layer}/{total or '?'} (print_error={err}, hms={len(hms)})."))
            return events, True

        if bad and not self.in_bad_state:
            events.append(("attention", f"Printer needs attention: state={state} layer={layer}/{total or '?'} err={err} hms={len(hms)}."))
        self.in_bad_state = bad

        # Watch for mc_remaining_time dropping while layer_num is frozen during RUNNING
        if state == "RUNNING" and isinstance(rem, (int, float)):
            if self.last_layer is not None and self.last_remaining_min is not None:
                if layer == self.last_layer and rem <= self.last_remaining_min - 5:
                    self.frozen_drops += 1
                    if self.frozen_drops == 2:
                        events.append(
                            (
                                "layer_stall",
                                f"mc_remaining_time dropped to {rem}m while layer_num stayed frozen at {layer}. Check printer.",
                            )
                        )
                elif layer > self.last_layer:
                    self.frozen_drops = 0
            self.last_layer = layer
            self.last_remaining_min = int(rem)

        return events, False

    def record_miss(self, err_msg: str) -> Optional[Tuple[str, str]]:
        self.consecutive_misses += 1
        if self.consecutive_misses == 3:
            return ("lost_contact", f"Lost contact for 3 consecutive polls: {err_msg}")
        return None


def run_alert_hook(cmd_template: Optional[str], event: str, message: str, sample: Optional[Dict[str, Any]] = None) -> None:
    if not cmd_template:
        return
    env = dict(os.environ)
    env["BAMBU_ALERT_EVENT"] = event
    env["BAMBU_ALERT_MESSAGE"] = message
    env["BAMBU_ALERT_STATE"] = str((sample or {}).get("gcode_state") or "")
    env["BAMBU_ALERT_LAYER"] = str((sample or {}).get("layer_num") or "")
    cmd = cmd_template.replace("{event}", shlex.quote(event)).replace("{message}", shlex.quote(message))
    try:
        subprocess.run(cmd, shell=True, env=env, timeout=45, check=False)
    except Exception:
        pass


def capture_once(
    cfg: bambu_lan.PrinterConfig,
    watch_dir: Path,
    printer_key: str,
    *,
    capture_camera: bool = True,
    use_rtsp: Optional[bool] = None,
    skip_cert_cn: bool = False,
    status_fn: Callable[..., Dict[str, Any]] = bambu_lan.get_status,
    camera_fn: Callable[..., Dict[str, Any]] = bambu_lan.save_camera_snapshot,
) -> Tuple[Path, Dict[str, Any]]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_dir = watch_dir / "runs" / stamp
    run_dir.mkdir(parents=True, exist_ok=True)

    st = dict(status_fn(cfg, skip_cert_cn=skip_cert_cn))
    camera_ok = False
    camera_err = None
    if capture_camera:
        jpg_path = run_dir / f"{printer_key}.jpg"
        try:
            camera_fn(cfg, jpg_path, use_rtsp=use_rtsp, skip_cert_cn=skip_cert_cn)
            camera_ok = jpg_path.is_file() and jpg_path.stat().st_size > bambu_lan.MIN_JPEG_BYTES
        except Exception as exc:
            camera_err = bambu_lan.redact(str(exc), cfg.access_code)

    st["camera_ok"] = camera_ok
    if camera_err:
        st["camera_error"] = camera_err

    status_payload = {printer_key: st}
    (run_dir / "status.json").write_text(json.dumps(status_payload, indent=2) + "\n", encoding="utf-8")
    return run_dir, st


def format_log_line(printer_key: str, st: Dict[str, Any]) -> str:
    return (
        f"{st.get('observed_utc', bambu_lan.utc_now())} {printer_key} "
        f"state={st.get('gcode_state')} "
        f"L={st.get('layer_num', '?')}/{st.get('total_layer_num', '?')} "
        f"pct={st.get('mc_percent', '?')}% "
        f"rem={st.get('mc_remaining_time', '?')}m "
        f"bed={st.get('bed_temper', '?')}/{st.get('bed_target_temper', '?')} "
        f"noz={st.get('nozzle_temper', '?')}/{st.get('nozzle_target_temper', '?')} "
        f"cam={'ok' if st.get('camera_ok') else 'no'} "
        f"err={st.get('print_error', 0)}"
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Detached read-only print watcher for Bambu Lab printers.")
    p.add_argument("--watch-dir", type=Path, required=True, help="Directory to store runs/<timestamp>/ and watch.log.")
    p.add_argument("--config", type=Path, default=None, help="Path to local gitignored printers.json.")
    p.add_argument(
        "--printer",
        default=None,
        help="Printer key for config lookup (case-insensitive) and status.json/JPEG naming (e.g. A1, P1S).",
    )
    p.add_argument("--ip", default=None, help="Override printer IP/host.")
    p.add_argument("--serial", default=None, help="Override printer serial.")
    p.add_argument("--job", default=None, help="Expected subtask_name; alerts and exits if job changes.")
    p.add_argument(
        "--close-layers",
        default="1-10,90%-100%",
        help="Dense monitoring layer bands (default: '1-10,90%%-100%%').",
    )
    p.add_argument("--close-interval", type=int, default=35, help="Poll interval (s) inside critical layer bands (default: 35).")
    p.add_argument("--normal-interval", type=int, default=75, help="Poll interval (s) outside critical layer bands (default: 75).")
    p.add_argument("--max-hours", type=float, default=12.0, help="Maximum watcher runtime in hours (default: 12).")
    p.add_argument("--no-camera", action="store_true", help="Poll MQTT status only (skip camera snapshots).")
    p.add_argument("--rtsp", action="store_true", help="Force RTSPS :322 camera snapshots via ffmpeg (X1C/H2D).")
    p.add_argument(
        "--on-alert",
        default=None,
        help="Optional shell command run on finish/error/pause/stall/lost-contact (receives BAMBU_ALERT_* env vars).",
    )
    p.add_argument("--once", action="store_true", help="Capture one telemetry/camera sample and exit.")
    p.add_argument("--json", action="store_true", help="Emit JSON output to stdout (useful with --once).")
    p.add_argument("--insecure-skip-cert-cn", action="store_true", help="Skip TLS certificate CN verification.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.watch_dir.mkdir(parents=True, exist_ok=True)
    log_file = args.watch_dir / "watch.log"

    with (args.watch_dir / "watch.lock").open("w", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"ERROR: Another watcher already holds {args.watch_dir / 'watch.lock'}", file=sys.stderr)
                return 2
        return _run_watch(args, log_file)


def _run_watch(args: argparse.Namespace, log_file: Path) -> int:
    cfg = bambu_lan.load_config(
        config_path=args.config,
        printer_name=args.printer,
        ip=args.ip,
        serial=args.serial,
    )
    printer_key = args.printer or cfg.model or cfg.name
    use_rtsp = True if args.rtsp else None

    def log(line: str, *, quiet_stdout: bool = False) -> None:
        if not quiet_stdout:
            print(line, flush=True)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    tracker = WatchTracker(expected_job=args.job)
    deadline = time.monotonic() + args.max_hours * 3600.0

    while True:
        try:
            run_dir, st = capture_once(
                cfg,
                args.watch_dir,
                printer_key,
                capture_camera=not args.no_camera,
                use_rtsp=use_rtsp,
                skip_cert_cn=args.insecure_skip_cert_cn,
            )
            log(format_log_line(printer_key, st), quiet_stdout=bool(args.json))
            events, should_stop = tracker.evaluate_sample(st)
            for ev, msg in events:
                log(f"ALERT [{ev}] {msg}", quiet_stdout=bool(args.json))
                run_alert_hook(args.on_alert, ev, msg, st)
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "printer": printer_key,
                            "run_dir": str(run_dir),
                            "status": st,
                            "events": [{"event": ev, "message": msg} for ev, msg in events],
                            "stopped": bool(args.once or should_stop),
                        },
                        indent=2,
                    ),
                    flush=True,
                )
            if args.once or should_stop:
                return 0

            total_layers = int(st.get("total_layer_num") or 0)
            layer_num = int(st.get("layer_num") or 0)
            close_set = parse_layer_ranges(args.close_layers, total_layers)
            state = str(st.get("gcode_state") or "")
            interval = args.close_interval if (layer_num in close_set or state == "PREPARE") else args.normal_interval
        except Exception as exc:
            err_text = bambu_lan.redact(str(exc), cfg.access_code)
            log(f"{bambu_lan.utc_now()} {printer_key} watch_error={type(exc).__name__}: {err_text}", quiet_stdout=bool(args.json))
            miss_ev = tracker.record_miss(err_text)
            if miss_ev:
                log(f"ALERT [{miss_ev[0]}] {miss_ev[1]}", quiet_stdout=bool(args.json))
                run_alert_hook(args.on_alert, miss_ev[0], miss_ev[1])
            if args.once:
                if args.json:
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "printer": printer_key,
                                "error": err_text,
                                "hint": "Run `python3 scripts/bambu_lan.py doctor` to check printer connectivity.",
                            },
                            indent=2,
                        )
                    )
                return 1
            interval = min(args.close_interval, 25)

        if time.monotonic() >= deadline:
            msg = f"Monitor window ({args.max_hours}h) ended."
            log(f"ALERT [window_ended] {msg}", quiet_stdout=bool(args.json))
            run_alert_hook(args.on_alert, "window_ended", msg)
            return 0
        time.sleep(max(1, interval))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (bambu_lan.BambuError, OSError, ValueError) as exc:
        secret = os.environ.get("BAMBU_ACCESS_CODE", "")
        err_msg = bambu_lan.redact(str(exc), secret)
        if "--json" in sys.argv:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": err_msg,
                        "hint": "Run `python3 scripts/bambu_lan.py doctor` to verify printer configuration.",
                    },
                    indent=2,
                )
            )
        else:
            print(f"ERROR: {err_msg}", file=sys.stderr)
        sys.exit(1)

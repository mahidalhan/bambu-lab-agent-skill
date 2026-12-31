#!/usr/bin/env python3
"""Resolve a Bambu Studio system preset (machine, process, or filament) through BOTH
its "inherits" chain AND "include" template lists into one flat JSON file usable by
Bambu Studio's headless CLI (--load-settings / --load-filaments).

Why this matters:
  Manually merging only "inherits" drops Bambu's "include" template entries, which
  can silently omit start G-code heating/homing commands and cause cold air-printing.

Usage:
  python3 scripts/flatten_preset.py --list machine --filter "A1"
  python3 scripts/flatten_preset.py machine "Bambu Lab A1 0.4 nozzle" prof/machine.json
  python3 scripts/flatten_preset.py process "0.20mm Standard @BBL A1" prof/process.json \\
      --override overrides.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

DEFAULT_PROFILE_CANDIDATES = (
    Path("/Applications/BambuStudio.app/Contents/Resources/profiles/BBL"),
    Path("/usr/share/BambuStudio/resources/profiles/BBL"),
    Path("/opt/bambu-studio/resources/profiles/BBL"),
    Path("C:/Program Files/Bambu Studio/resources/profiles/BBL"),
)

META_KEYS = ("name", "instantiation", "inherits", "include")


def find_profiles_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.is_dir():
            raise FileNotFoundError(f"Profiles directory not found: {explicit}")
        return explicit
    env = os.environ.get("BAMBU_PROFILES_DIR")
    if env:
        candidate = Path(env).expanduser()
        if not candidate.is_dir():
            raise FileNotFoundError(f"BAMBU_PROFILES_DIR does not exist: {candidate}")
        return candidate
    for candidate in DEFAULT_PROFILE_CANDIDATES:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        "Could not locate Bambu Studio profiles directory. "
        "Pass --profiles-dir or set BAMBU_PROFILES_DIR."
    )


def load_index(profiles_dir: Path, kind: str) -> Dict[str, Dict[str, Any]]:
    kind_dir = profiles_dir / kind
    if not kind_dir.is_dir():
        raise FileNotFoundError(f"Profile kind directory not found: {kind_dir}")
    index: Dict[str, Dict[str, Any]] = {}
    for file_path in sorted(kind_dir.glob("*.json")):
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            index[data["name"]] = data
    return index


def parse_includes(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        parsed = json.loads(raw.replace("'", '"'))
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    raise ValueError(f"Unsupported 'include' value: {raw!r}")


def resolve_preset(
    index: Dict[str, Dict[str, Any]],
    name: str,
    seen: Tuple[str, ...] = (),
    included_log: List[str] | None = None,
) -> Dict[str, Any]:
    if name in seen:
        cycle = " -> ".join(seen + (name,))
        raise ValueError(f"Cyclic preset inheritance detected: {cycle}")
    if name not in index:
        raise KeyError(f"Preset not found: {name!r}")

    node = index[name]
    result: Dict[str, Any] = {}
    parent = node.get("inherits")
    if parent:
        result = resolve_preset(index, parent, seen + (name,), included_log)

    for inc_name in parse_includes(node.get("include")):
        if included_log is not None and inc_name not in included_log:
            included_log.append(inc_name)
        inc_resolved = resolve_preset(index, inc_name, seen + (name,), included_log)
        for k, v in inc_resolved.items():
            if k not in META_KEYS:
                result[k] = v

    for k, v in node.items():
        if k != "include":
            result[k] = v
    return result


def parse_set_override(expr: str, existing: Any = None) -> Tuple[str, Any]:
    if "=" not in expr:
        raise ValueError(f"Invalid --set expression (expected key=value): {expr!r}")
    key, raw_val = expr.split("=", 1)
    key = key.strip()
    stripped = raw_val.strip()
    if stripped.startswith(("[", "{")):
        return key, json.loads(stripped)
    if stripped.startswith('"') and stripped.endswith('"') and len(stripped) >= 2:
        val: Any = json.loads(stripped)
    else:
        val = stripped
    # Bambu Studio CLI expects string scalars and single-element string lists for array keys.
    if isinstance(existing, list) and (not existing or all(isinstance(x, str) for x in existing)):
        return key, [str(val)]
    return key, str(val)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Flatten Bambu Studio system presets (inherits + include) for headless CLI slicing."
    )
    parser.add_argument(
        "kind",
        choices=("machine", "process", "filament"),
        help="Preset category to resolve or list.",
    )
    parser.add_argument("name", nargs="?", help="Exact Bambu preset name.")
    parser.add_argument("out", type=Path, nargs="?", help="Output flattened JSON path.")
    parser.add_argument(
        "--profiles-dir",
        type=Path,
        default=None,
        help="Path to Bambu Studio resources/profiles/BBL directory.",
    )
    parser.add_argument(
        "--override",
        type=Path,
        default=None,
        help="Optional JSON file of key/value overrides applied last.",
    )
    parser.add_argument(
        "--set",
        dest="sets",
        action="append",
        default=[],
        help="Inline override key=value (matches Bambu Studio string / string-list JSON types). Repeatable.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List selectable preset names in this kind (instantiation=true) and exit.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="With --list, include internal base and template presets (instantiation=false).",
    )
    parser.add_argument(
        "--filter",
        default="",
        help="Case-insensitive substring filter used with --list.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output (for --list as well as flatten summaries).",
    )
    args = parser.parse_args(argv)

    profiles_dir = find_profiles_dir(args.profiles_dir)
    index = load_index(profiles_dir, args.kind)

    if args.list:
        needle = args.filter.lower()
        matches = [
            n
            for n in sorted(index)
            if (args.all or str(index[n].get("instantiation", "true")).lower() != "false")
            and needle in n.lower()
        ]
        if args.json:
            print(
                json.dumps(
                    {"kind": args.kind, "profiles_dir": str(profiles_dir), "count": len(matches), "presets": matches},
                    indent=2,
                )
            )
        else:
            for n in matches:
                print(n)
        return 0

    if not args.name or args.out is None:
        parser.error("Provide NAME and OUT.json (or pass --list to browse available presets).")

    included: List[str] = []
    flat = resolve_preset(index, args.name, included_log=included)

    chain: List[str] = []
    cur: str | None = args.name
    while cur:
        chain.append(cur)
        cur = index[cur].get("inherits")

    overrides: Dict[str, Any] = {}
    if args.override is not None:
        overrides.update(json.loads(args.override.read_text(encoding="utf-8")))
    for expr in args.sets:
        raw_key = expr.split("=", 1)[0].strip() if "=" in expr else ""
        k, v = parse_set_override(expr, existing=flat.get(raw_key))
        overrides[k] = v

    flat.update(overrides)
    flat.pop("inherits", None)
    flat.pop("include", None)
    flat["from"] = flat.get("from", "system")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(flat, indent=2) + "\n", encoding="utf-8")

    summary = {
        "kind": args.kind,
        "name": args.name,
        "out": str(args.out),
        "keys": len(flat),
        "inherits_chain": chain,
        "included_templates": included,
        "overrides_applied": sorted(overrides),
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": "Run `python3 scripts/flatten_preset.py <machine|process|filament> --list --json` or set BAMBU_PROFILES_DIR / --profiles-dir.",
                },
                indent=2,
            )
        )
        sys.exit(1)

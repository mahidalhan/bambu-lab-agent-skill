# Bambu Lab LAN Mode & Agent Connection Setup

Connect `scripts/bambu_lan.py` and `scripts/watch_print.py` directly to your Bambu Lab printer over your local network — no cloud account, no GUI clicking, and zero pip dependencies for core MQTT, FTPS, and A1/P1S camera frames.

---

## 1. Enable LAN Only Mode + Developer Mode on the Printer

Newer Bambu Lab firmware requires **Developer Mode** (in addition to **LAN Only Mode**) for local MQTT control commands (`print`, `pause`, `resume`, `stop`, `skip-objects`).

| Printer | Where to find LAN Mode & credentials on the screen |
|---|---|
| **A1 / A1 mini** | **Settings → LAN Only Mode** → toggle **LAN Only Mode** ON, then toggle **Developer Mode** ON. Read **IP Address** and **Access Code** here. Find **Serial Number** under **Settings → Device → Printer SN**. |
| **P1S / P1P** | **Settings (gear) → WLAN** → scroll to **LAN Only Mode** (ON) and **Developer Mode** (ON). Note **IP** and **Access Code**. Find **Serial Number** under **Settings → Device**. |
| **X1C / X1E** | **Settings → Network → LAN Only Mode** (ON) + **Developer Mode** (ON). Note **IP** and **Access Code**. Find **Serial Number** under **Settings → General → Device Info**. |
| **H2D** | **Settings → Network → LAN Only Mode** (ON) + **Developer Mode** (ON). Note **IP**, **Access Code**, and **Serial Number** under **Settings → Device**. |

**Router tip:** Assign a static DHCP lease for your printer's MAC address so `<printer-ip>` never changes between reboots. (`bambu_lan.py` also verifies that the printer's TLS certificate subject Common Name matches `<serial>`, so it refuses to talk to the wrong machine if an IP shifts.)

---

## 2. Configure Credentials Safely

Never commit printer IPs, serial numbers, or access codes to git. Choose either environment variables or a local gitignored `printers.json`.

### Option A — Environment variables

```bash
export BAMBU_IP="<printer-ip>"
export BAMBU_SERIAL="<serial>"
export BAMBU_ACCESS_CODE="<access-code>"
```

### Option B — Local `printers.json` (gitignored)

```bash
cp printers.example.json printers.json
chmod 600 printers.json
# Edit printers.json with your real IP, serial, and 8-character access code
```

`printers.json`, `.env`, and `*.local.json` are all listed in `.gitignore`. When using `printers.json`, pass `--printer a1` (or omit it to use `"default"`).

---

## 3. Test Read-Only Status & Live Camera

```bash
# 1. Pull live MQTT telemetry (state, temps, layer, HMS/errors, spool/AMS)
python3 scripts/bambu_lan.py status

# 2. Grab a live camera frame (A1 / P1S native TLS :6000 — zero pip deps)
python3 scripts/bambu_lan.py camera --out frame.jpg

# For X1C / H2D cameras (RTSPS :322 — requires ffmpeg installed on PATH):
python3 scripts/bambu_lan.py --printer x1c camera --rtsp --out frame.jpg
```

---

## 4. Local Ports & Transports Used

| Port | Protocol | Purpose | Dependencies |
|---|---|---|---|
| `8883/tcp` | MQTT v3.1.1 over TLS | Telemetry (`status`) & gated commands (`print`, `pause`, `resume`, `stop`, `skip-objects`) | Python 3 stdlib only |
| `990/tcp` | Implicit FTPS (TLS session reuse) | Rate-limited `.gcode.3mf` upload + byte-for-byte SHA-256 readback | Python 3 stdlib only |
| `6000/tcp` | Bambu binary JPEG stream over TLS | Live camera snapshots on **A1 / A1 mini / P1S / P1P** | Python 3 stdlib only |
| `322/tcp` | RTSPS (`rtsps://bblp:<access-code>@<printer-ip>:322/streaming/live/1`) | Live camera snapshots on **X1C / X1E / H2D** | Optional `ffmpeg` |

---

## 5. Troubleshooting

- **Certificate CN mismatch error:** Your IP likely points to a different printer, or `BAMBU_SERIAL` has a typo. Confirm the 15-character serial on the printer screen.
- **MQTT auth rejected:** Confirm the 8-character **Access Code** (regenerate it in LAN Only Mode if needed) and verify **LAN Only Mode** is enabled.
- **Print / pause / skip rejected (`print_error` or ignored):** Confirm **Developer Mode** is toggled ON in the printer's LAN settings.
- **FTPS timeout or SHA-256 readback mismatch:** Wi-Fi interference or a worn microSD card can corrupt fast bursts. Lower `--rate-limit` (e.g. `--rate-limit 81920` for 80 KiB/s). `bambu_lan.py upload` automatically quarantines any mismatched remote file as `.bad.bin` and exits non-zero so a broken slice is never started.
- **H2D / X1C `Unsupported print file path` on `print`:** Use `--url-scheme "ftp://{name}"` (or set `"url_scheme": "ftp://{name}"` in `printers.json`) instead of A1/P1S's `file:///sdcard/{name}`.

#!/usr/bin/env python3
"""Pure-stdlib Bambu Lab LAN Mode CLI (A1, P1S, X1C, H2D).

Zero third-party Python dependencies required:
- MQTT v3.1.1 over TLS (:8883) for live telemetry and gated print commands
- Implicit FTPS (:990, TLS session reuse) with rate limiting + mandatory SHA-256 readback
- Native Bambu TLS (:6000) JPEG camera grabber for A1 / P1S (optional ffmpeg --rtsp for X1C / H2D)
- Pure-stdlib X.509 DER subject-CN verification against the configured printer serial

Credentials are loaded ONLY from environment variables (BAMBU_IP, BAMBU_SERIAL,
BAMBU_ACCESS_CODE) or a gitignored JSON config file (--config printers.json).
Access codes are never printed or written to output.

Safety:
- All mutating commands (print, pause, resume, stop, skip-objects) refuse to send
  unless --yes is explicitly passed, printing a dry-run summary and exiting code 2.
- upload always verifies remote content via full SHA-256 readback and quarantines
  any corrupt remote file as .bad.bin before exiting non-zero.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import ftplib
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

CN_OID = b"\x55\x04\x03"  # 2.5.4.3 id-at-commonName
DEFAULT_RATE_LIMIT = 131072  # 128 KiB/s
DEFAULT_CHUNK_SIZE = 8192
MAX_MQTT_BODY = 2_000_000
MIN_JPEG_BYTES = 1000
MAX_JPEG_BYTES = 5_000_000


DEFAULT_STUDIO_CANDIDATES = (
    Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
    Path("/usr/bin/bambu-studio"),
    Path("/usr/local/bin/bambu-studio"),
    Path("/opt/bambu-studio/bambu-studio"),
    Path("C:/Program Files/Bambu Studio/bambu-studio.exe"),
)

DEFAULT_PROFILES_CANDIDATES = (
    Path("/Applications/BambuStudio.app/Contents/Resources/profiles/BBL"),
    Path("/usr/share/BambuStudio/resources/profiles/BBL"),
    Path("/opt/bambu-studio/resources/profiles/BBL"),
    Path("C:/Program Files/Bambu Studio/resources/profiles/BBL"),
)


def discover_bambu_studio_cli(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    env_map = os.environ if env is None else env
    explicit = env_map.get("BAMBU_STUDIO_CLI")
    if explicit and Path(explicit).expanduser().is_file():
        return str(Path(explicit).expanduser())
    for candidate in DEFAULT_STUDIO_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    for binary in ("BambuStudio", "bambu-studio"):
        found = shutil.which(binary)
        if found:
            return found
    return None


def discover_bambu_profiles_dir(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    env_map = os.environ if env is None else env
    explicit = env_map.get("BAMBU_PROFILES_DIR")
    if explicit and Path(explicit).expanduser().is_dir():
        return str(Path(explicit).expanduser())
    for candidate in DEFAULT_PROFILES_CANDIDATES:
        if candidate.is_dir():
            return str(candidate)
    return None


def _resolve_dry_run_url_scheme(
    *,
    config_path: Optional[Path] = None,
    printer_name: Optional[str] = None,
    explicit_scheme: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> str:
    """Best-effort url_scheme lookup for dry-run print previews without requiring valid credentials."""
    if explicit_scheme:
        return explicit_scheme
    env_map = os.environ if env is None else env
    if env_map.get("BAMBU_URL_SCHEME"):
        return env_map["BAMBU_URL_SCHEME"].strip()
    candidate = config_path if config_path is not None else (Path("printers.json") if Path("printers.json").is_file() else None)
    if candidate is not None and candidate.is_file():
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(raw.get("printers"), dict):
                printers_map = raw["printers"]
                key = printer_name or raw.get("default")
                resolved = key if key in printers_map else None
                if resolved is None and isinstance(key, str):
                    matches = [k for k in printers_map if k.lower() == key.lower()]
                    if len(matches) == 1:
                        resolved = matches[0]
                if resolved and printers_map[resolved].get("url_scheme"):
                    return str(printers_map[resolved]["url_scheme"]).strip()
            elif isinstance(raw, dict) and raw.get("url_scheme"):
                return str(raw["url_scheme"]).strip()
        except (OSError, json.JSONDecodeError):
            pass
    return "file:///sdcard/{name}"


class BambuError(Exception):
    """Operational, protocol, or safety-gate error."""


@dataclasses.dataclass(frozen=True)
class PrinterConfig:
    ip: str
    serial: str
    access_code: str
    model: str = ""
    camera: str = "tls6000"
    url_scheme: str = "file:///sdcard/{name}"
    name: str = "printer"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def redact(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "****")


def _validate_config(cfg: PrinterConfig) -> PrinterConfig:
    for field_name, val in (("ip", cfg.ip), ("serial", cfg.serial), ("access_code", cfg.access_code)):
        if not val or val.startswith("<") or val.endswith(">"):
            raise BambuError(
                f"Missing or placeholder printer {field_name}. "
                "Set BAMBU_IP / BAMBU_SERIAL / BAMBU_ACCESS_CODE or configure a local printers.json "
                "(see references/lan-setup.md)."
            )
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", cfg.ip):
        raise BambuError(f"Invalid printer host/IP format: {cfg.ip!r}")
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,32}", cfg.serial):
        raise BambuError("Invalid printer serial format")
    if len(cfg.access_code) < 6 or any(ch.isspace() for ch in cfg.access_code):
        raise BambuError("Invalid access code format (expected 8-character LAN access code)")
    return cfg


def load_config(
    *,
    config_path: Optional[Path] = None,
    printer_name: Optional[str] = None,
    ip: Optional[str] = None,
    serial: Optional[str] = None,
    access_code: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> PrinterConfig:
    env_map = os.environ if env is None else env
    entry: Dict[str, Any] = {}
    chosen_name = printer_name or "printer"

    candidate_cfg = config_path
    if candidate_cfg is None and Path("printers.json").is_file():
        if not (env_map.get("BAMBU_IP") or env_map.get("BAMBU_HOST") or ip):
            candidate_cfg = Path("printers.json")

    if candidate_cfg is not None:
        if not candidate_cfg.is_file():
            raise BambuError(f"Config file not found: {candidate_cfg}")
        raw = json.loads(candidate_cfg.read_text(encoding="utf-8"))
        if isinstance(raw.get("printers"), dict):
            printers_map = raw["printers"]
            key = printer_name or raw.get("default")
            resolved_key = key if key in printers_map else None
            if resolved_key is None and isinstance(key, str):
                lower_key = key.lower()
                matches = [k for k in printers_map if k.lower() == lower_key]
                if len(matches) == 1:
                    resolved_key = matches[0]
            if not resolved_key:
                avail = sorted(printers_map.keys())
                raise BambuError(f"Printer {key!r} not found in {candidate_cfg}. Available: {avail}")
            entry = dict(printers_map[resolved_key])
            chosen_name = resolved_key
        elif isinstance(raw, dict):
            entry = dict(raw)
        else:
            raise BambuError(f"Invalid JSON structure in {candidate_cfg}")

    final_ip = (ip or env_map.get("BAMBU_IP") or env_map.get("BAMBU_HOST") or entry.get("ip") or "").strip()
    final_serial = (serial or env_map.get("BAMBU_SERIAL") or entry.get("serial") or "").strip()
    final_code = (access_code or env_map.get("BAMBU_ACCESS_CODE") or entry.get("access_code") or "").strip()
    model = str(entry.get("model") or env_map.get("BAMBU_MODEL") or "").strip()
    camera = str(entry.get("camera") or env_map.get("BAMBU_CAMERA") or "tls6000").strip().lower()
    url_scheme = str(entry.get("url_scheme") or env_map.get("BAMBU_URL_SCHEME") or "file:///sdcard/{name}").strip()

    return _validate_config(
        PrinterConfig(
            ip=final_ip,
            serial=final_serial,
            access_code=final_code,
            model=model,
            camera=camera,
            url_scheme=url_scheme,
            name=chosen_name,
        )
    )


# ---------------------------------------------------------------------------
# Pure-stdlib X.509 DER Subject Common Name parser (zero cryptography dep)
# ---------------------------------------------------------------------------

def _der_read_tlv(data: bytes, offset: int) -> Tuple[int, bytes, int]:
    if offset >= len(data):
        raise ValueError("Unexpected end of DER data")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise ValueError("Truncated DER length")
    first = data[offset]
    offset += 1
    if first & 0x80:
        nbytes = first & 0x7F
        if nbytes == 0 or offset + nbytes > len(data):
            raise ValueError("Invalid DER multi-byte length")
        length = int.from_bytes(data[offset : offset + nbytes], "big")
        offset += nbytes
    else:
        length = first
    end = offset + length
    if end > len(data):
        raise ValueError("DER element exceeds buffer length")
    return tag, data[offset:end], end


def _der_children(data: bytes) -> List[Tuple[int, bytes]]:
    items: List[Tuple[int, bytes]] = []
    pos = 0
    while pos < len(data):
        tag, val, pos = _der_read_tlv(data, pos)
        items.append((tag, val))
    return items


def extract_cert_subject_cns(der_bytes: bytes) -> List[str]:
    """Extract subject Common Name (OID 2.5.4.3) strings from a DER X.509 certificate."""
    tag, cert_body, _ = _der_read_tlv(der_bytes, 0)
    if tag != 0x30:
        raise ValueError("DER certificate must start with SEQUENCE")
    cert_fields = _der_children(cert_body)
    if not cert_fields or cert_fields[0][0] != 0x30:
        raise ValueError("Missing TBSCertificate SEQUENCE")
    tbs_fields = _der_children(cert_fields[0][1])
    # TBSCertificate: optional [0] version (0xA0), serial, sig, issuer, validity, subject
    subject_idx = 5 if (tbs_fields and tbs_fields[0][0] == 0xA0) else 4
    if len(tbs_fields) <= subject_idx or tbs_fields[subject_idx][0] != 0x30:
        raise ValueError("Missing subject Name SEQUENCE in TBSCertificate")

    cns: List[str] = []
    for rdn_tag, rdn_val in _der_children(tbs_fields[subject_idx][1]):
        if rdn_tag != 0x31:  # SET
            continue
        for atv_tag, atv_val in _der_children(rdn_val):
            if atv_tag != 0x30:  # SEQUENCE
                continue
            pair = _der_children(atv_val)
            if len(pair) == 2 and pair[0][0] == 0x06 and pair[0][1] == CN_OID:
                cns.append(pair[1][1].decode("utf-8", errors="replace"))
    return cns


def make_tls_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def verify_tls_identity(sock: ssl.SSLSocket, expected_serial: str, *, skip_check: bool = False) -> None:
    if skip_check:
        return
    der = sock.getpeercert(binary_form=True)
    if not der:
        raise BambuError("Printer did not present a TLS certificate")
    cns = extract_cert_subject_cns(der)
    if cns != [expected_serial]:
        raise BambuError(
            f"Printer TLS certificate CN {cns!r} does not match configured serial {expected_serial!r}. "
            "Check that BAMBU_IP points to the intended printer."
        )


# ---------------------------------------------------------------------------
# Pure-stdlib MQTT v3.1.1 wire helpers + TLS :8883 client
# ---------------------------------------------------------------------------

def mqtt_encode_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def mqtt_encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > 268_435_455:
        raise ValueError(f"MQTT remaining length out of range: {length}")
    out = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length:
            digit |= 0x80
        out.append(digit)
        if not length:
            break
    return bytes(out)


def mqtt_decode_packet(buf: bytearray) -> Optional[Tuple[int, bytes]]:
    """Pop one complete MQTT packet (first_byte, body) from buf, or return None if incomplete."""
    if len(buf) < 2:
        return None
    length = 0
    multiplier = 1
    idx = 1
    while idx < len(buf) and idx <= 4:
        byte = buf[idx]
        length += (byte & 0x7F) * multiplier
        idx += 1
        if not (byte & 0x80):
            if length > MAX_MQTT_BODY:
                raise BambuError(f"Oversized MQTT packet ({length} bytes)")
            if len(buf) < idx + length:
                return None
            kind = buf[0]
            body = bytes(buf[idx : idx + length])
            del buf[: idx + length]
            return kind, body
        multiplier *= 128
    if idx > 4 and len(buf) > 4 and (buf[4] & 0x80):
        raise BambuError("Malformed MQTT remaining length encoding")
    return None


def mqtt_build_packet(first_byte: int, body: bytes) -> bytes:
    return bytes([first_byte]) + mqtt_encode_remaining_length(len(body)) + body


def mqtt_build_connect(client_id: str, username: str, password: str, keepalive: int = 30) -> bytes:
    # Protocol "MQTT", level 4 (3.1.1), flags 0xC2 (username + password + clean session)
    body = (
        mqtt_encode_string("MQTT")
        + struct.pack("!BBH", 4, 0xC2, keepalive)
        + mqtt_encode_string(client_id)
        + mqtt_encode_string(username)
        + mqtt_encode_string(password)
    )
    return mqtt_build_packet(0x10, body)


def mqtt_build_subscribe(packet_id: int, topic: str, qos: int = 0) -> bytes:
    body = struct.pack("!H", packet_id) + mqtt_encode_string(topic) + bytes([qos])
    return mqtt_build_packet(0x82, body)


def mqtt_build_publish(topic: str, payload: bytes) -> bytes:
    body = mqtt_encode_string(topic) + payload
    return mqtt_build_packet(0x30, body)


def mqtt_parse_publish(first_byte: int, body: bytes) -> Tuple[str, Optional[int], bytes]:
    if len(body) < 2:
        raise BambuError("Truncated MQTT PUBLISH packet")
    topic_len = struct.unpack("!H", body[:2])[0]
    offset = 2 + topic_len
    if offset > len(body):
        raise BambuError("Truncated MQTT PUBLISH topic")
    topic = body[2:offset].decode("utf-8", errors="replace")
    qos = (first_byte >> 1) & 0x03
    packet_id = None
    if qos in (1, 2):
        if offset + 2 > len(body):
            raise BambuError("Truncated MQTT PUBLISH packet_id")
        packet_id = struct.unpack("!H", body[offset : offset + 2])[0]
        offset += 2
    return topic, packet_id, body[offset:]


class BambuMQTT:
    def __init__(self, cfg: PrinterConfig, *, timeout: float = 10.0, skip_cert_cn: bool = False):
        self.cfg = cfg
        self.buffer = bytearray()
        raw_sock = socket.create_connection((cfg.ip, 8883), timeout=timeout)
        self.sock = make_tls_context().wrap_socket(raw_sock, server_hostname=cfg.ip)
        self.sock.settimeout(timeout)
        try:
            verify_tls_identity(self.sock, cfg.serial, skip_check=skip_cert_cn)
            cid = "bambu-skill-" + uuid.uuid4().hex[:12]
            self.sock.sendall(mqtt_build_connect(cid, "bblp", cfg.access_code))
            kind, body = self.receive(time.monotonic() + timeout)
            if kind != 0x20 or len(body) < 2 or body[1] != 0:
                code = body[1] if len(body) >= 2 else -1
                raise BambuError(f"MQTT authentication rejected (CONNACK code={code})")
            self.sock.sendall(mqtt_build_subscribe(1, f"device/{cfg.serial}/report", qos=0))
            sub_deadline = time.monotonic() + timeout
            while True:
                kind, body = self.receive(sub_deadline)
                if kind == 0x90:
                    if len(body) < 3 or body[2] == 0x80:
                        raise BambuError("MQTT subscription to device report topic was rejected")
                    break
                # Busy printers may deliver a queued PUBLISH before SUBACK; acknowledge QoS 1 and keep waiting.
                if (kind >> 4) == 3 and ((kind >> 1) & 0x03) == 1:
                    _, packet_id, _ = mqtt_parse_publish(kind, body)
                    if packet_id is not None:
                        self.sock.sendall(mqtt_build_packet(0x40, struct.pack("!H", packet_id)))
        except BaseException:
            self.sock.close()
            raise

    def receive(self, deadline: float) -> Tuple[int, bytes]:
        while time.monotonic() < deadline:
            pkt = mqtt_decode_packet(self.buffer)
            if pkt is not None:
                return pkt
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.sock.settimeout(max(0.05, min(1.0, remaining)))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise BambuError("Printer closed the MQTT connection")
            self.buffer.extend(chunk)
        raise TimeoutError("Timed out waiting for MQTT packet")

    def publish_json(self, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.sock.sendall(mqtt_build_publish(f"device/{self.cfg.serial}/request", raw))

    def next_report(self, deadline: float) -> Dict[str, Any]:
        while True:
            kind, body = self.receive(deadline)
            if (kind >> 4) != 3:  # Not PUBLISH
                continue
            _, packet_id, payload = mqtt_parse_publish(kind, body)
            if packet_id is not None and ((kind >> 1) & 0x03) == 1:
                self.sock.sendall(mqtt_build_packet(0x40, struct.pack("!H", packet_id)))
            return json.loads(payload.decode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.sendall(mqtt_build_packet(0xE0, b""))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


@contextmanager
def open_mqtt(cfg: PrinterConfig, *, timeout: float = 10.0, skip_cert_cn: bool = False) -> Iterator[BambuMQTT]:
    client = BambuMQTT(cfg, timeout=timeout, skip_cert_cn=skip_cert_cn)
    try:
        yield client
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Pure-stdlib Implicit FTPS (:990) with TLS session reuse
# ---------------------------------------------------------------------------

class BambuFTPS(ftplib.FTP_TLS):
    def connect(self, host: str = "", port: int = 990, timeout: float = 30.0, source_address=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        raw = socket.create_connection((host, port), timeout, source_address)
        self.sock = self.context.wrap_socket(raw, server_hostname=host)
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd: str, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


@contextmanager
def open_ftps(cfg: PrinterConfig, *, timeout: float = 60.0, skip_cert_cn: bool = False) -> Iterator[BambuFTPS]:
    client = BambuFTPS(context=make_tls_context(), timeout=timeout)
    try:
        client.connect(cfg.ip, port=990, timeout=timeout)
        verify_tls_identity(client.sock, cfg.serial, skip_check=skip_cert_cn)
        client.login("bblp", cfg.access_code)
        client.prot_p()
        yield client
    finally:
        try:
            client.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Pure-stdlib Native A1 / P1S Camera Frame Grabber (:6000) + Optional RTSP
# ---------------------------------------------------------------------------

def build_tls6000_auth(access_code: str) -> bytes:
    return (
        struct.pack("<IIII", 0x40, 0x3000, 0, 0)
        + b"bblp".ljust(32, b"\0")
        + access_code.encode("utf-8")[:32].ljust(32, b"\0")
    )


def _read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.recv(n - len(buf)) if hasattr(stream, "recv") else stream.read(n - len(buf))
        if not chunk:
            raise ConnectionError("Camera stream closed before frame completed")
        buf.extend(chunk)
    return bytes(buf)


def read_tls6000_frame(stream: Any) -> bytes:
    """Read one JPEG frame from Bambu's TLS :6000 binary stream."""
    header = _read_exact(stream, 16)
    payload_size = struct.unpack("<I", header[:4])[0]
    if not (MIN_JPEG_BYTES < payload_size < MAX_JPEG_BYTES):
        raise BambuError(f"Unexpected camera frame size in header: {payload_size}")
    img = _read_exact(stream, payload_size)
    if img[:2] != b"\xff\xd8" or img[-2:] != b"\xff\xd9":
        raise BambuError("Camera payload is not a complete JPEG frame (missing SOI/EOI markers)")
    return img


def grab_camera_tls6000(
    cfg: PrinterConfig,
    *,
    timeout: float = 20.0,
    skip_frames: int = 0,
    skip_cert_cn: bool = False,
) -> bytes:
    if skip_frames < 0:
        raise BambuError("--skip-frames must be >= 0")
    raw = socket.create_connection((cfg.ip, 6000), timeout=min(timeout, 10.0))
    with make_tls_context().wrap_socket(raw, server_hostname=cfg.ip) as sock:
        sock.settimeout(timeout)
        verify_tls_identity(sock, cfg.serial, skip_check=skip_cert_cn)
        sock.sendall(build_tls6000_auth(cfg.access_code))
        frame = b""
        for _ in range(skip_frames + 1):
            frame = read_tls6000_frame(sock)
        return frame


def grab_camera_rtsp(cfg: PrinterConfig, out_path: Path, *, timeout: float = 30.0) -> bytes:
    url = f"rtsps://bblp:{cfg.access_code}@{cfg.ip}:322/streaming/live/1"
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-rtsp_transport",
                "tcp",
                "-timeout",
                str(int(timeout * 1_000_000)),
                "-i",
                url,
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 10,
        )
    except FileNotFoundError as exc:
        raise BambuError("ffmpeg is required for --rtsp camera snapshots (X1C/H2D) and was not found on PATH") from exc

    if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size <= MIN_JPEG_BYTES:
        err = redact((proc.stderr or "").strip(), cfg.access_code)
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise BambuError(f"RTSP snapshot failed (rc={proc.returncode}): {err[-300:]}")
    data = tmp_path.read_bytes()
    tmp_path.unlink(missing_ok=True)
    return data


# ---------------------------------------------------------------------------
# High-level Operations
# ---------------------------------------------------------------------------

def get_status(cfg: PrinterConfig, *, timeout: float = 15.0, raw: bool = False, skip_cert_cn: bool = False) -> Dict[str, Any]:
    printing: Dict[str, Any] = {}
    modules: List[Dict[str, Any]] = []
    with open_mqtt(cfg, timeout=min(timeout, 10.0), skip_cert_cn=skip_cert_cn) as client:
        client.publish_json({"info": {"sequence_id": "1", "command": "get_version"}})
        client.publish_json({"pushing": {"sequence_id": "2", "command": "pushall"}})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                report = client.next_report(deadline)
            except TimeoutError:
                break
            if isinstance(report.get("print"), dict):
                printing.update(report["print"])
            if isinstance(report.get("info"), dict) and isinstance(report["info"].get("module"), list):
                modules = report["info"]["module"]
            if "gcode_state" in printing and ("nozzle_temper" in printing or "sdcard" in printing):
                if modules or time.monotonic() + 2.0 > deadline:
                    break

    if "gcode_state" not in printing:
        raise BambuError("Authenticated over MQTT, but no fresh printer telemetry arrived before timeout")

    if raw:
        return {"observed_utc": utc_now(), "printer": cfg.name, "print": printing, "modules": modules}

    fields = (
        "gcode_state",
        "print_type",
        "subtask_name",
        "gcode_file",
        "mc_percent",
        "layer_num",
        "total_layer_num",
        "mc_remaining_time",
        "nozzle_temper",
        "nozzle_target_temper",
        "bed_temper",
        "bed_target_temper",
        "nozzle_diameter",
        "nozzle_type",
        "spd_lvl",
        "spd_mag",
        "sdcard",
        "print_error",
        "hms",
        "s_obj",
        "hw_switch_state",
    )
    summary: Dict[str, Any] = {
        "observed_utc": utc_now(),
        "printer": cfg.name,
        "model": cfg.model or None,
    }
    for key in fields:
        if key in printing:
            summary[key] = printing[key]

    vt = printing.get("vt_tray")
    if isinstance(vt, dict):
        summary["external_spool"] = {
            k: vt[k] for k in ("tray_type", "tray_color", "tray_sub_brands", "nozzle_temp_min", "nozzle_temp_max") if k in vt
        }

    ams_root = printing.get("ams")
    if isinstance(ams_root, dict) and isinstance(ams_root.get("ams"), list):
        units = []
        for unit in ams_root["ams"]:
            trays = [
                {k: t[k] for k in ("id", "tray_type", "tray_color", "remain") if k in t}
                for t in unit.get("tray", [])
                if isinstance(t, dict)
            ]
            units.append({"id": unit.get("id"), "humidity": unit.get("humidity"), "trays": trays})
        summary["ams"] = units

    if modules:
        summary["firmware_modules"] = [
            {k: m[k] for k in ("name", "sw_ver", "hw_ver") if k in m} for m in modules if isinstance(m, dict)
        ]
    return summary


def save_camera_snapshot(
    cfg: PrinterConfig,
    out_path: Path,
    *,
    use_rtsp: Optional[bool] = None,
    skip_frames: int = 0,
    timeout: float = 20.0,
    skip_cert_cn: bool = False,
) -> Dict[str, Any]:
    rtsp = (cfg.camera == "rtsp") if use_rtsp is None else use_rtsp
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if rtsp:
        data = grab_camera_rtsp(cfg, out_path, timeout=timeout)
        transport = "rtsps:322"
    else:
        data = grab_camera_tls6000(cfg, timeout=timeout, skip_frames=skip_frames, skip_cert_cn=skip_cert_cn)
        transport = "tls:6000"
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_bytes(data)
    tmp_path.replace(out_path)
    return {
        "ok": True,
        "out": str(out_path),
        "bytes": len(data),
        "transport": transport,
        "skip_frames": 0 if rtsp else skip_frames,
        "observed_utc": utc_now(),
    }


def run_doctor(
    *,
    config_path: Optional[Path] = None,
    printer_name: Optional[str] = None,
    ip: Optional[str] = None,
    serial: Optional[str] = None,
    offline: bool = False,
    with_camera: bool = False,
    timeout: float = 10.0,
    skip_cert_cn: bool = False,
    env: Optional[Dict[str, str]] = None,
    status_fn=get_status,
    camera_fn=grab_camera_tls6000,
) -> Dict[str, Any]:
    env_map = os.environ if env is None else env
    studio_cli = discover_bambu_studio_cli(env_map)
    profiles_dir = discover_bambu_profiles_dir(env_map)
    ffmpeg_path = shutil.which("ffmpeg")
    next_actions: List[str] = []

    if not studio_cli:
        next_actions.append("Install Bambu Studio or export BAMBU_STUDIO_CLI=/path/to/BambuStudio.")
    if not profiles_dir:
        next_actions.append("Set BAMBU_PROFILES_DIR to Bambu Studio's resources/profiles/BBL directory.")

    # Inspect config cleanly without ever printing access_code
    cfg_source = "none"
    if ip or env_map.get("BAMBU_IP") or env_map.get("BAMBU_HOST"):
        cfg_source = "env/flags"
    elif config_path is not None:
        cfg_source = str(config_path)
    elif Path("printers.json").is_file():
        cfg_source = "printers.json"

    cfg_obj: Optional[PrinterConfig] = None
    cfg_info: Dict[str, Any]
    try:
        cfg_obj = load_config(
            config_path=config_path,
            printer_name=printer_name,
            ip=ip,
            serial=serial,
            env=env_map,
        )
        cfg_info = {
            "ok": True,
            "source": cfg_source,
            "printer": cfg_obj.name,
            "model": cfg_obj.model or None,
            "ip_set": True,
            "serial_set": True,
            "access_code_set": True,
            "camera": cfg_obj.camera,
            "url_scheme": cfg_obj.url_scheme,
            "error": None,
        }
    except (BambuError, OSError, json.JSONDecodeError) as exc:
        cfg_info = {
            "ok": False,
            "source": cfg_source,
            "printer": printer_name,
            "ip_set": bool(ip or env_map.get("BAMBU_IP") or env_map.get("BAMBU_HOST")),
            "serial_set": bool(serial or env_map.get("BAMBU_SERIAL")),
            "access_code_set": bool(env_map.get("BAMBU_ACCESS_CODE")),
            "error": str(exc),
        }
        next_actions.append(
            "Configure BAMBU_IP / BAMBU_SERIAL / BAMBU_ACCESS_CODE or copy printers.example.json -> printers.json (see references/lan-setup.md)."
        )

    network: Optional[Dict[str, Any]] = None
    ready_to_connect = False

    if not offline and cfg_obj is not None:
        network = {}
        # 1. MQTT :8883 live probe
        t0 = time.monotonic()
        try:
            st = status_fn(cfg_obj, timeout=timeout, skip_cert_cn=skip_cert_cn)
            network["mqtt_8883"] = {
                "ok": True,
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "cert_cn_checked": not skip_cert_cn,
                "gcode_state": st.get("gcode_state"),
                "layer_num": st.get("layer_num"),
                "total_layer_num": st.get("total_layer_num"),
                "error": None,
            }
            ready_to_connect = True
        except Exception as exc:
            err = redact(str(exc), cfg_obj.access_code)
            network["mqtt_8883"] = {
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "cert_cn_checked": not skip_cert_cn,
                "error": err,
            }
            next_actions.append("Check LAN Only Mode + Developer Mode, IP, serial, and 8-char access code (see references/lan-setup.md).")

        # 2. Camera transport probe
        if cfg_obj.camera == "rtsp":
            t1 = time.monotonic()
            try:
                with socket.create_connection((cfg_obj.ip, 322), timeout=min(timeout, 5.0)):
                    pass
                network["rtsp_322"] = {
                    "ok": bool(ffmpeg_path),
                    "tcp_reachable": True,
                    "ffmpeg_available": bool(ffmpeg_path),
                    "latency_ms": round((time.monotonic() - t1) * 1000.0, 1),
                    "error": None if ffmpeg_path else "ffmpeg not found on PATH",
                }
                if not ffmpeg_path:
                    next_actions.append("Install ffmpeg on PATH for X1C/H2D RTSP (:322) camera snapshots.")
            except OSError as exc:
                network["rtsp_322"] = {
                    "ok": False,
                    "tcp_reachable": False,
                    "ffmpeg_available": bool(ffmpeg_path),
                    "latency_ms": round((time.monotonic() - t1) * 1000.0, 1),
                    "error": redact(str(exc), cfg_obj.access_code),
                }
        else:
            t1 = time.monotonic()
            try:
                if with_camera:
                    jpg = camera_fn(cfg_obj, timeout=timeout, skip_cert_cn=skip_cert_cn)
                    network["camera_6000"] = {
                        "ok": True,
                        "latency_ms": round((time.monotonic() - t1) * 1000.0, 1),
                        "cert_cn_checked": not skip_cert_cn,
                        "frame_bytes": len(jpg),
                        "error": None,
                    }
                else:
                    raw_s = socket.create_connection((cfg_obj.ip, 6000), timeout=min(timeout, 5.0))
                    with make_tls_context().wrap_socket(raw_s, server_hostname=cfg_obj.ip) as sock:
                        sock.settimeout(min(timeout, 5.0))
                        verify_tls_identity(sock, cfg_obj.serial, skip_check=skip_cert_cn)
                    network["camera_6000"] = {
                        "ok": True,
                        "latency_ms": round((time.monotonic() - t1) * 1000.0, 1),
                        "cert_cn_checked": not skip_cert_cn,
                        "error": None,
                    }
            except Exception as exc:
                network["camera_6000"] = {
                    "ok": False,
                    "latency_ms": round((time.monotonic() - t1) * 1000.0, 1),
                    "cert_cn_checked": not skip_cert_cn,
                    "error": redact(str(exc), cfg_obj.access_code),
                }
    elif offline:
        ready_to_connect = bool(cfg_info["ok"])

    ready_to_slice = bool(studio_cli and profiles_dir)
    ok = ready_to_slice and (ready_to_connect if not offline else True)
    return {
        "ok": ok,
        "mode": "offline" if offline else "online",
        "observed_utc": utc_now(),
        "python_version": platform.python_version(),
        "bambu_studio_cli": studio_cli,
        "bambu_profiles_dir": profiles_dir,
        "ffmpeg_path": ffmpeg_path,
        "config": cfg_info,
        "network": network,
        "ready_to_slice": ready_to_slice,
        "ready_to_connect": ready_to_connect,
        "next_actions": next_actions,
    }


def upload_and_verify(
    cfg: PrinterConfig,
    local_file: Path,
    *,
    remote_name: Optional[str] = None,
    rate_limit: int = DEFAULT_RATE_LIMIT,
    overwrite: bool = False,
    timeout: float = 120.0,
    skip_cert_cn: bool = False,
    ftps_opener=open_ftps,
    sleep_fn=time.sleep,
) -> Dict[str, Any]:
    if not local_file.is_file():
        raise BambuError(f"Local file not found: {local_file}")
    if rate_limit <= 0:
        raise BambuError("--rate-limit must be a positive integer (bytes/sec)")

    target_name = (remote_name or local_file.name).lstrip("/")
    local_bytes = local_file.read_bytes()
    local_size = len(local_bytes)
    local_sha = hashlib.sha256(local_bytes).hexdigest()

    # 1. Rate-limited upload over implicit FTPS
    stor_note = None
    with ftps_opener(cfg, timeout=timeout, skip_cert_cn=skip_cert_cn) as ftp:
        ftp.voidcmd("TYPE I")
        existing = None
        try:
            existing = ftp.size(target_name)
        except ftplib.error_perm:
            existing = None
        if existing is not None:
            if not overwrite:
                raise BambuError(
                    f"Remote file {target_name!r} already exists ({existing} bytes). "
                    "Use a unique --remote-name or pass --overwrite."
                )
            ftp.delete(target_name)

        with local_file.open("rb") as src, ftp.transfercmd("STOR " + target_name) as conn:
            t0 = time.monotonic()
            sent = 0
            while True:
                chunk = src.read(DEFAULT_CHUNK_SIZE)
                if not chunk:
                    break
                conn.sendall(chunk)
                sent += len(chunk)
                expected_elapsed = sent / float(rate_limit)
                ahead = expected_elapsed - (time.monotonic() - t0)
                if ahead > 0:
                    sleep_fn(ahead)
        try:
            ftp.voidresp()
        except (TimeoutError, OSError, ftplib.Error) as exc:
            stor_note = f"{type(exc).__name__} on STOR finalize; full readback determines integrity"

    # 2. Mandatory full byte-for-byte SHA-256 readback on a fresh FTPS session
    h = hashlib.sha256()
    read_bytes = 0
    with ftps_opener(cfg, timeout=timeout, skip_cert_cn=skip_cert_cn) as ftp:
        ftp.voidcmd("TYPE I")
        remote_size = ftp.size(target_name)
        with ftp.transfercmd("RETR " + target_name) as conn:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                h.update(chunk)
                read_bytes += len(chunk)
        try:
            ftp.voidresp()
        except (TimeoutError, OSError, ftplib.Error):
            pass

    got_sha = h.hexdigest()
    if remote_size != local_size or read_bytes != local_size or got_sha != local_sha:
        quarantine_name = target_name + ".bad.bin"
        quarantined = False
        try:
            with ftps_opener(cfg, timeout=30.0, skip_cert_cn=skip_cert_cn) as ftp:
                ftp.rename(target_name, quarantine_name)
                quarantined = True
        except Exception:
            quarantined = False
        raise BambuError(
            f"FTPS SHA-256 readback MISMATCH for {target_name!r}: "
            f"local={local_sha} ({local_size}B) vs remote={got_sha} ({read_bytes}B, size={remote_size}). "
            f"Quarantined={quarantined} ({quarantine_name}). Do NOT print this file."
        )

    return {
        "ok": True,
        "local_file": str(local_file),
        "remote_name": target_name,
        "bytes": local_size,
        "sha256": local_sha,
        "readback_verified": True,
        "rate_limit_bps": rate_limit,
        "stor_note": stor_note,
        "observed_utc": utc_now(),
    }


def build_print_payload(
    *,
    remote_file: str,
    plate: int = 1,
    subtask_name: Optional[str] = None,
    bed_type: str = "textured_plate",
    url_scheme: str = "file:///sdcard/{name}",
    bed_leveling: bool = True,
    use_ams: bool = False,
    ams_mapping: Optional[List[int]] = None,
    timelapse: bool = False,
    md5: str = "",
) -> Dict[str, Any]:
    clean_name = remote_file.lstrip("/")
    sub = subtask_name or clean_name.removesuffix(".gcode.3mf").removesuffix(".3mf")
    cmd_body: Dict[str, Any] = {
        "sequence_id": str(int(time.time()) % 100000),
        "command": "project_file",
        "param": f"Metadata/plate_{plate}.gcode",
        "url": url_scheme.format(name=clean_name),
        "file": clean_name,
        "subtask_name": sub,
        "md5": md5,
        "project_id": "0",
        "profile_id": "0",
        "task_id": "0",
        "subtask_id": "0",
        "bed_type": bed_type,
        "timelapse": bool(timelapse),
        "bed_leveling": bool(bed_leveling),
        "flow_cali": False,
        "vibration_cali": False,
        "layer_inspect": False,
        "use_ams": bool(use_ams),
    }
    if ams_mapping is not None:
        cmd_body["ams_mapping"] = ams_mapping
    return {"print": cmd_body}


def build_control_payload(command: str, *, obj_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "sequence_id": str(int(time.time()) % 100000),
        "command": command,
    }
    if command == "skip_objects":
        if not obj_ids:
            raise BambuError("skip-objects requires at least one integer identify_id")
        body["obj_list"] = obj_ids
    return {"print": body}


def send_mqtt_command(
    cfg: PrinterConfig,
    payload: Dict[str, Any],
    *,
    expect_command: str,
    timeout: float = 20.0,
    skip_cert_cn: bool = False,
) -> Dict[str, Any]:
    ack = None
    with open_mqtt(cfg, timeout=min(timeout, 10.0), skip_cert_cn=skip_cert_cn) as client:
        client.publish_json(payload)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                report = client.next_report(deadline)
            except TimeoutError:
                break
            pr = report.get("print")
            if isinstance(pr, dict) and pr.get("command") == expect_command:
                ack = {k: pr[k] for k in ("command", "result", "reason", "error_code") if k in pr}
                break
    return {
        "sent": True,
        "command": expect_command,
        "ack": ack,
        "checkpoint": None if ack else "No ack before timeout. Query live status; NEVER resend automatically.",
        "observed_utc": utc_now(),
    }


def _extract_plate_md5(local_3mf: Path, plate: int) -> str:
    member = f"Metadata/plate_{plate}.gcode"
    with zipfile.ZipFile(local_3mf) as zf:
        if member not in zf.namelist():
            raise BambuError(f"{member} not found in {local_3mf}")
        return hashlib.md5(zf.read(member)).hexdigest()


def _parse_int_list(raw: str) -> List[int]:
    vals: List[int] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        try:
            num = int(tok)
        except ValueError as exc:
            raise BambuError(f"Expected comma-separated integer IDs, got {tok!r}") from exc
        if num < 0:
            raise BambuError(f"ID must be non-negative, got {num}")
        vals.append(num)
    if not vals:
        raise BambuError("At least one integer ID is required")
    return vals


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Pure-stdlib Bambu Lab LAN Mode CLI (status, camera, SHA-256 FTPS upload, gated MQTT control)."
    )
    p.add_argument("--config", type=Path, default=None, help="Path to local gitignored printers.json.")
    p.add_argument("--printer", default=None, help="Printer key inside printers.json (defaults to 'default').")
    p.add_argument("--ip", default=None, help="Override printer IP/host (prefer BAMBU_IP env or printers.json).")
    p.add_argument("--serial", default=None, help="Override printer serial (prefer BAMBU_SERIAL env or printers.json).")
    p.add_argument(
        "--insecure-skip-cert-cn",
        action="store_true",
        help="Skip TLS certificate subject-CN == serial verification (not recommended).",
    )
    p.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency).")

    sub = p.add_subparsers(dest="cmd", required=True)

    s_doc = sub.add_parser("doctor", help="Single-call preflight check (Python, Bambu CLI, config, MQTT :8883, camera :6000).")
    s_doc.add_argument("--offline", action="store_true", help="Skip live network checks (verify local slicer/config only).")
    s_doc.add_argument("--with-camera", action="store_true", help="Grab one live JPEG frame in memory to test camera stream.")
    s_doc.add_argument("--timeout", type=float, default=10.0, help="Per-probe network timeout in seconds (default: 10).")
    s_doc.add_argument("--json", action="store_true", help="Output JSON (default).")

    s_status = sub.add_parser("status", help="Read live MQTT :8883 printer telemetry JSON.")
    s_status.add_argument("--timeout", type=float, default=15.0, help="Seconds to wait for telemetry (default: 15).")
    s_status.add_argument("--raw", action="store_true", help="Output full raw MQTT print/info payload.")
    s_status.add_argument("--json", action="store_true", help="Output JSON (default).")

    s_cam = sub.add_parser("camera", help="Grab one live camera JPEG frame (TLS :6000 for A1/P1S; --rtsp for X1C/H2D).")
    s_cam.add_argument("--out", type=Path, required=True, help="Output JPEG path.")
    s_cam.add_argument("--rtsp", action="store_true", help="Use RTSPS :322 via ffmpeg (for X1C/H2D).")
    s_cam.add_argument("--tls6000", action="store_true", help="Force native TLS :6000 stream (for A1/P1S).")
    s_cam.add_argument(
        "--skip-frames",
        type=int,
        default=0,
        help="Discard N initial TLS :6000 frames before saving (useful when waking chamber LED; default: 0).",
    )
    s_cam.add_argument("--timeout", type=float, default=20.0, help="Capture timeout in seconds (default: 20).")
    s_cam.add_argument("--json", action="store_true", help="Output JSON (default).")

    s_up = sub.add_parser("upload", help="Rate-limited FTPS :990 upload with mandatory full SHA-256 readback.")
    s_up.add_argument("--file", type=Path, required=True, help="Local .gcode.3mf file to upload.")
    s_up.add_argument("--remote-name", default=None, help="Remote filename on SD card (defaults to local basename).")
    s_up.add_argument(
        "--rate-limit",
        type=int,
        default=DEFAULT_RATE_LIMIT,
        help=f"Max upload speed in bytes/sec (default: {DEFAULT_RATE_LIMIT}).",
    )
    s_up.add_argument("--overwrite", action="store_true", help="Replace existing remote file if present.")
    s_up.add_argument("--timeout", type=float, default=120.0, help="FTPS timeout in seconds (default: 120).")
    s_up.add_argument("--json", action="store_true", help="Output JSON (default).")

    s_print = sub.add_parser("print", help="Start a verified remote .gcode.3mf via MQTT project_file (requires --yes).")
    s_print.add_argument("--remote-file", required=True, help="Remote path/filename on SD card (e.g. /model.gcode.3mf).")
    s_print.add_argument("--plate", type=int, default=1, help="Plate number inside 3MF (default: 1).")
    s_print.add_argument("--local-file", type=Path, default=None, help="Optional local .gcode.3mf to compute exact plate MD5.")
    s_print.add_argument("--md5", default="", help="Optional G-code MD5 hex if --local-file is omitted.")
    s_print.add_argument("--subtask-name", default=None, help="Optional subtask name (defaults to remote stem).")
    s_print.add_argument("--bed-type", default="textured_plate", help="Bed type metadata (default: textured_plate).")
    s_print.add_argument("--url-scheme", default=None, help="Override URL scheme (e.g. 'file:///sdcard/{name}' or 'ftp://{name}').")
    s_print.add_argument("--bed-leveling", action=argparse.BooleanOptionalAction, default=True, help="Enable bed leveling (default: true).")
    s_print.add_argument("--use-ams", action="store_true", help="Enable AMS filament mapping.")
    s_print.add_argument("--ams-mapping", default=None, help="Comma-separated AMS slot indices (e.g. 0 or 2).")
    s_print.add_argument("--timelapse", action="store_true", help="Enable timelapse (default: false).")
    s_print.add_argument("--yes", action="store_true", help="Required to actually send the start command.")
    s_print.add_argument("--json", action="store_true", help="Output JSON (default).")

    for action in ("pause", "resume", "stop"):
        s_act = sub.add_parser(action, help=f"Send MQTT {action} command (requires --yes).")
        s_act.add_argument("--yes", action="store_true", help=f"Required to actually send {action}.")
        s_act.add_argument("--json", action="store_true", help="Output JSON (default).")

    s_skip = sub.add_parser(
        "skip-objects",
        help="Skip failed object(s) mid-print using slice_info.config identify_id (requires --yes).",
    )
    s_skip.add_argument(
        "--ids",
        required=True,
        help="Comma-separated identify_id integers from audit_3mf.py / slice_info.config (NEVER plate_1.json bbox_objects[].id).",
    )
    s_skip.add_argument("--yes", action="store_true", help="Required to actually send skip_objects.")
    s_skip.add_argument("--json", action="store_true", help="Output JSON (default).")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "doctor":
        report = run_doctor(
            config_path=args.config,
            printer_name=args.printer,
            ip=args.ip,
            serial=args.serial,
            offline=args.offline,
            with_camera=args.with_camera,
            timeout=args.timeout,
            skip_cert_cn=args.insecure_skip_cert_cn,
        )
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    # For mutating commands without --yes, check and print dry-run payload BEFORE requiring live network/credentials.
    if args.cmd == "print":
        md5 = args.md5
        if args.local_file is not None:
            md5 = _extract_plate_md5(args.local_file, args.plate)
        ams_map = _parse_int_list(args.ams_mapping) if args.ams_mapping else None
        if not args.yes:
            scheme = _resolve_dry_run_url_scheme(
                config_path=args.config,
                printer_name=args.printer,
                explicit_scheme=args.url_scheme,
            )
            payload = build_print_payload(
                remote_file=args.remote_file,
                plate=args.plate,
                subtask_name=args.subtask_name,
                bed_type=args.bed_type,
                url_scheme=scheme,
                bed_leveling=args.bed_leveling,
                use_ams=args.use_ams,
                ams_mapping=ams_map,
                timelapse=args.timelapse,
                md5=md5,
            )
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "sent": False,
                        "reason": (
                            "Refusing to start print without --yes. Confirm explicit operator approval, "
                            "bed clear, live nozzle extrusion check, and SHA-256 upload readback first."
                        ),
                        "payload": payload,
                    },
                    indent=2,
                )
            )
            return 2

        cfg = load_config(config_path=args.config, printer_name=args.printer, ip=args.ip, serial=args.serial)
        final_scheme = args.url_scheme or cfg.url_scheme
        payload = build_print_payload(
            remote_file=args.remote_file,
            plate=args.plate,
            subtask_name=args.subtask_name,
            bed_type=args.bed_type,
            url_scheme=final_scheme,
            bed_leveling=args.bed_leveling,
            use_ams=args.use_ams,
            ams_mapping=ams_map,
            timelapse=args.timelapse,
            md5=md5,
        )
        res = send_mqtt_command(cfg, payload, expect_command="project_file", skip_cert_cn=args.insecure_skip_cert_cn)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd in ("pause", "resume", "stop", "skip-objects"):
        obj_ids = _parse_int_list(args.ids) if args.cmd == "skip-objects" else None
        cmd_name = "skip_objects" if args.cmd == "skip-objects" else args.cmd
        payload = build_control_payload(cmd_name, obj_ids=obj_ids)
        if not args.yes:
            note = (
                "Pass --yes only after confirming object IDs are identify_id from audit_3mf.py / "
                "Metadata/slice_info.config (NEVER bbox_objects[].id from plate_1.json) and mapping "
                "against the A1/P1S camera axis law."
                if cmd_name == "skip_objects"
                else f"Refusing to send {cmd_name} without --yes."
            )
            print(json.dumps({"dry_run": True, "sent": False, "reason": note, "payload": payload}, indent=2))
            return 2

        cfg = load_config(config_path=args.config, printer_name=args.printer, ip=args.ip, serial=args.serial)
        res = send_mqtt_command(cfg, payload, expect_command=cmd_name, skip_cert_cn=args.insecure_skip_cert_cn)
        if cmd_name == "skip_objects":
            res["reminder"] = (
                "Bambu firmware applies skip_objects at the next object/layer boundary. "
                "Capture a live camera frame 20-30 s later to confirm the skipped part stopped growing."
            )
        print(json.dumps(res, indent=2))
        return 0

    cfg = load_config(config_path=args.config, printer_name=args.printer, ip=args.ip, serial=args.serial)

    if args.cmd == "status":
        res = get_status(cfg, timeout=args.timeout, raw=args.raw, skip_cert_cn=args.insecure_skip_cert_cn)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "camera":
        use_rtsp = True if args.rtsp else (False if args.tls6000 else None)
        res = save_camera_snapshot(
            cfg,
            args.out,
            use_rtsp=use_rtsp,
            skip_frames=args.skip_frames,
            timeout=args.timeout,
            skip_cert_cn=args.insecure_skip_cert_cn,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "upload":
        res = upload_and_verify(
            cfg,
            args.file,
            remote_name=args.remote_name,
            rate_limit=args.rate_limit,
            overwrite=args.overwrite,
            timeout=args.timeout,
            skip_cert_cn=args.insecure_skip_cert_cn,
        )
        print(json.dumps(res, indent=2))
        return 0

    parser.error(f"Unknown command: {args.cmd}")
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (BambuError, OSError, ValueError, zipfile.BadZipFile, ftplib.Error, TimeoutError) as exc:
        secret = os.environ.get("BAMBU_ACCESS_CODE", "")
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": redact(str(exc), secret),
                    "hint": "Run `python3 scripts/bambu_lan.py doctor` to diagnose config/network issues (see references/lan-setup.md).",
                },
                indent=2,
            )
        )
        sys.exit(1)

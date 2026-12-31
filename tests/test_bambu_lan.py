#!/usr/bin/env python3
"""Offline stdlib unit tests for scripts/bambu_lan.py and scripts/watch_print.py."""

from __future__ import annotations

import ftplib
import hashlib
import io
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bambu_lan
import watch_print


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def _der_name_cn(cn: str) -> bytes:
    oid = _der_tlv(0x06, bambu_lan.CN_OID)
    val = _der_tlv(0x0C, cn.encode("utf-8"))
    atv = _der_tlv(0x30, oid + val)
    rdn = _der_tlv(0x31, atv)
    return _der_tlv(0x30, rdn)


def build_synthetic_x509_der(issuer_cn: str, subject_cn: str, *, include_v3_version: bool = True) -> bytes:
    fields = []
    if include_v3_version:
        fields.append(_der_tlv(0xA0, _der_tlv(0x02, b"\x02")))  # [0] EXPLICIT v3
    fields.append(_der_tlv(0x02, b"\x01"))  # serialNumber
    fields.append(_der_tlv(0x30, b""))  # signature
    fields.append(_der_name_cn(issuer_cn))  # issuer
    fields.append(_der_tlv(0x30, b""))  # validity
    fields.append(_der_name_cn(subject_cn))  # subject
    tbs = _der_tlv(0x30, b"".join(fields))
    return _der_tlv(0x30, tbs + _der_tlv(0x30, b"") + _der_tlv(0x03, b"\x00"))


class _FakeConn:
    def __init__(self, store: dict, name: str, mode: str, corrupt_read: bool = False):
        self.store = store
        self.name = name
        self.mode = mode
        self.corrupt_read = corrupt_read
        self.buf = bytearray()
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.mode == "w":
            self.store[self.name] = bytes(self.buf)

    def sendall(self, data: bytes):
        self.buf.extend(data)

    def recv(self, n: int) -> bytes:
        data = self.store[self.name]
        if self.corrupt_read and self._pos == 0 and data:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
            self.store[self.name + "__corrupted_once"] = data
        src = self.store.get(self.name + "__corrupted_once", data) if self.corrupt_read else data
        chunk = src[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk


class _FakeFTPS:
    def __init__(self, store: dict, *, corrupt_read: bool = False):
        self.store = store
        self.corrupt_read = corrupt_read

    def voidcmd(self, cmd: str):
        return "200 OK"

    def voidresp(self):
        return "226 Transfer complete"

    def size(self, name: str):
        if name not in self.store:
            raise ftplib.error_perm("550 Not found")
        return len(self.store[name])

    def delete(self, name: str):
        self.store.pop(name, None)

    def rename(self, src: str, dst: str):
        self.store[dst] = self.store.pop(src)

    def transfercmd(self, cmd: str):
        op, name = cmd.split(" ", 1)
        if op == "STOR":
            return _FakeConn(self.store, name, "w")
        if op == "RETR":
            return _FakeConn(self.store, name, "r", corrupt_read=self.corrupt_read)
        raise ValueError(cmd)


class BambuLanTests(unittest.TestCase):
    def run_cli(self, script: str, *args: str, env=None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / script), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_x509_der_subject_cn_ignores_issuer(self):
        der_v3 = build_synthetic_x509_der("Bambu Lab CA", "SERIAL123456789", include_v3_version=True)
        self.assertEqual(bambu_lan.extract_cert_subject_cns(der_v3), ["SERIAL123456789"])

        der_v1 = build_synthetic_x509_der("Other CA", "SERIAL987654321", include_v3_version=False)
        self.assertEqual(bambu_lan.extract_cert_subject_cns(der_v1), ["SERIAL987654321"])

    def test_mqtt_varint_and_packet_roundtrip(self):
        for size in (0, 1, 127, 128, 16383, 16384, 65536):
            enc = bambu_lan.mqtt_encode_remaining_length(size)
            pkt = bytes([0x30]) + enc + (b"x" * size)
            buf = bytearray(pkt)
            decoded = bambu_lan.mqtt_decode_packet(buf)
            self.assertIsNotNone(decoded)
            self.assertEqual(decoded[0], 0x30)
            self.assertEqual(len(decoded[1]), size)
            self.assertEqual(len(buf), 0)

        # Fragmented multi-packet stream
        p1 = bambu_lan.mqtt_build_connect("cid-1", "bblp", "code1234")
        p2 = bambu_lan.mqtt_build_subscribe(7, "device/SN1/report")
        p3 = bambu_lan.mqtt_build_publish("device/SN1/request", b'{"print":{"command":"pause"}}')
        stream = p1 + p2 + p3
        buf = bytearray()
        packets = []
        for i in range(0, len(stream), 5):
            buf.extend(stream[i : i + 5])
            while True:
                pkt = bambu_lan.mqtt_decode_packet(buf)
                if pkt is None:
                    break
                packets.append(pkt)
        self.assertEqual([k for k, _ in packets], [0x10, 0x82, 0x30])
        topic, pid, payload = bambu_lan.mqtt_parse_publish(packets[2][0], packets[2][1])
        self.assertEqual(topic, "device/SN1/request")
        self.assertIsNone(pid)
        self.assertEqual(json.loads(payload), {"print": {"command": "pause"}})

        # QoS 1 publish parsing
        qos1_body = bambu_lan.mqtt_encode_string("device/SN1/report") + struct.pack("!H", 42) + b'{"ok":1}'
        topic, pid, payload = bambu_lan.mqtt_parse_publish(0x32, qos1_body)
        self.assertEqual(topic, "device/SN1/report")
        self.assertEqual(pid, 42)
        self.assertEqual(payload, b'{"ok":1}')

    def test_tls6000_camera_frame_parser(self):
        auth = bambu_lan.build_tls6000_auth("12345678")
        self.assertEqual(len(auth), 80)
        self.assertEqual(struct.unpack("<IIII", auth[:16]), (0x40, 0x3000, 0, 0))
        self.assertTrue(auth[16:48].startswith(b"bblp\x00"))
        self.assertTrue(auth[48:80].startswith(b"12345678\x00"))

        fake_jpeg = b"\xff\xd8" + (b"\xAB" * 2048) + b"\xff\xd9"
        framed = struct.pack("<IIII", len(fake_jpeg), 0, 0, 0) + fake_jpeg

        # Test fragmented socket read
        s_rx, s_tx = socket.socketpair()
        try:
            def writer():
                for i in range(0, len(framed), 113):
                    s_tx.sendall(framed[i : i + 113])
                s_tx.close()

            t = threading.Thread(target=writer, daemon=True)
            t.start()
            got = bambu_lan.read_tls6000_frame(s_rx)
            t.join(timeout=2)
            self.assertEqual(got, fake_jpeg)
        finally:
            s_rx.close()

        # Reject invalid size header
        bad_size = struct.pack("<IIII", 10, 0, 0, 0) + (b"\x00" * 10)
        with self.assertRaises(bambu_lan.BambuError):
            bambu_lan.read_tls6000_frame(io.BytesIO(bad_size))

        # Reject non-JPEG payload
        bad_img = struct.pack("<IIII", 2000, 0, 0, 0) + (b"NOTAJPEG" * 250)
        with self.assertRaises(bambu_lan.BambuError):
            bambu_lan.read_tls6000_frame(io.BytesIO(bad_img))

        # Test skip_frames reads N+1 frames and returns the last one
        frame_a = b"\xff\xd8" + (b"\x11" * 1500) + b"\xff\xd9"
        frame_b = b"\xff\xd8" + (b"\x22" * 1500) + b"\xff\xd9"
        frame_c = b"\xff\xd8" + (b"\x33" * 1500) + b"\xff\xd9"
        multi = (
            struct.pack("<IIII", len(frame_a), 0, 0, 0) + frame_a
            + struct.pack("<IIII", len(frame_b), 0, 0, 0) + frame_b
            + struct.pack("<IIII", len(frame_c), 0, 0, 0) + frame_c
        )
        stream = io.BytesIO(multi)
        got_last = b""
        for _ in range(2 + 1):
            got_last = bambu_lan.read_tls6000_frame(stream)
        self.assertEqual(got_last, frame_c)

    def test_mqtt_subscribe_handles_intervening_publish_before_suback(self):
        # Verify BambuMQTT.__init__ survives a queued PUBLISH arriving before SUBACK
        from unittest import mock as _mock

        cfg = bambu_lan.PrinterConfig(ip="printer.local", serial="SN1234567890123", access_code="abcd1234")
        s_client, s_server = socket.socketpair()
        try:
            def broker():
                buf = bytearray()
                def read_pkt():
                    while True:
                        pkt = bambu_lan.mqtt_decode_packet(buf)
                        if pkt is not None:
                            return pkt
                        chunk = s_server.recv(4096)
                        if not chunk:
                            return None
                        buf.extend(chunk)
                # 1. Read CONNECT -> reply CONNACK OK
                k, _ = read_pkt()
                assert k == 0x10
                s_server.sendall(b"\x20\x02\x00\x00")
                # 2. Read SUBSCRIBE -> send intervening QoS-1 PUBLISH BEFORE SUBACK!
                k, _ = read_pkt()
                assert k == 0x82
                qos1_pub_body = bambu_lan.mqtt_encode_string(f"device/{cfg.serial}/report") + struct.pack("!H", 9) + b'{"print":{}}'
                s_server.sendall(bambu_lan.mqtt_build_packet(0x32, qos1_pub_body))
                # Expect PUBACK for packet_id 9
                k, body = read_pkt()
                assert k == 0x40 and body == struct.pack("!H", 9)
                # Now send SUBACK
                s_server.sendall(b"\x90\x03\x00\x01\x00")
                # Wait for DISCONNECT
                read_pkt()
                s_server.close()

            t = threading.Thread(target=broker, daemon=True)
            t.start()
            fake_ctx = _mock.MagicMock()
            fake_ctx.wrap_socket.return_value = s_client
            with _mock.patch.object(bambu_lan.socket, "create_connection", return_value=s_client), \
                 _mock.patch.object(bambu_lan, "make_tls_context", return_value=fake_ctx):
                client = bambu_lan.BambuMQTT(cfg, timeout=3.0, skip_cert_cn=True)
                client.close()
            t.join(timeout=3)
            self.assertFalse(t.is_alive())
        finally:
            try:
                s_client.close()
            except OSError:
                pass
            try:
                s_server.close()
            except OSError:
                pass

    def test_print_dry_run_uses_configured_x1c_h2d_url_scheme(self):
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "printers.json"
            pfile.write_text(
                json.dumps(
                    {
                        "default": "a1",
                        "printers": {
                            "a1": {"ip": "<printer-ip>", "serial": "<serial>", "access_code": "<access-code>", "url_scheme": "file:///sdcard/{name}"},
                            "h2d": {"ip": "<printer-ip>", "serial": "<serial>", "access_code": "<access-code>", "url_scheme": "ftp://{name}"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            res = self.run_cli(
                "bambu_lan.py", "--config", str(pfile), "--printer", "H2D", "print", "--remote-file", "/box.gcode.3mf"
            )
            self.assertEqual(res.returncode, 2)
            data = json.loads(res.stdout)
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["payload"]["print"]["url"], "ftp://box.gcode.3mf")

    def test_doctor_offline_and_online_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_cli = Path(tmp) / "BambuStudio"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_prof = Path(tmp) / "BBL"
            fake_prof.mkdir()
            env = {
                "BAMBU_STUDIO_CLI": str(fake_cli),
                "BAMBU_PROFILES_DIR": str(fake_prof),
                "BAMBU_IP": "printer.local",
                "BAMBU_SERIAL": "SN0000000000001",
                "BAMBU_ACCESS_CODE": "secret99",
            }
            # Offline doctor passes and NEVER leaks access_code
            off = bambu_lan.run_doctor(offline=True, env=env)
            self.assertTrue(off["ok"])
            self.assertTrue(off["ready_to_slice"])
            self.assertTrue(off["ready_to_connect"])
            self.assertNotIn("secret99", json.dumps(off))

            # Online doctor with mocked status + camera
            on = bambu_lan.run_doctor(
                offline=False,
                with_camera=True,
                env=env,
                status_fn=lambda _c, **_kw: {"gcode_state": "IDLE", "layer_num": 0, "total_layer_num": 0},
                camera_fn=lambda _c, **_kw: b"\xff\xd8" + b"\x00" * 2000 + b"\xff\xd9",
            )
            self.assertTrue(on["ok"])
            self.assertTrue(on["network"]["mqtt_8883"]["ok"])
            self.assertEqual(on["network"]["camera_6000"]["frame_bytes"], 2004)
            self.assertNotIn("secret99", json.dumps(on))

    def test_ftps_upload_sha256_pass_and_corrupt_quarantine(self):
        cfg = bambu_lan.PrinterConfig(ip="printer.local", serial="SERIAL123456789", access_code="abcd1234")
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "plate.gcode.3mf"
            payload = b"PK\x03\x04" + (b"A" * 20000)
            sample.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            # Clean pass
            store: dict = {}

            @contextmanager
            def ok_opener(*_args, **_kwargs):
                yield _FakeFTPS(store, corrupt_read=False)

            res = bambu_lan.upload_and_verify(cfg, sample, ftps_opener=ok_opener, sleep_fn=lambda _s: None)
            self.assertTrue(res["readback_verified"])
            self.assertEqual(res["sha256"], expected_sha)
            self.assertIn("plate.gcode.3mf", store)

            # Refuse overwrite unless explicitly enabled
            with self.assertRaises(bambu_lan.BambuError):
                bambu_lan.upload_and_verify(cfg, sample, ftps_opener=ok_opener, sleep_fn=lambda _s: None)

            # Corrupt readback -> quarantine as .bad.bin & raise
            bad_store: dict = {}

            @contextmanager
            def bad_opener(*_args, **_kwargs):
                yield _FakeFTPS(bad_store, corrupt_read=True)

            with self.assertRaises(bambu_lan.BambuError) as ctx:
                bambu_lan.upload_and_verify(cfg, sample, ftps_opener=bad_opener, sleep_fn=lambda _s: None)
            self.assertIn("MISMATCH", str(ctx.exception))
            self.assertNotIn("plate.gcode.3mf", bad_store)
            self.assertIn("plate.gcode.3mf.bad.bin", bad_store)

    def test_yes_safety_refusal_on_all_mutating_commands(self):
        cases = [
            ["print", "--remote-file", "/test.gcode.3mf", "--plate", "1"],
            ["pause"],
            ["resume"],
            ["stop"],
            ["skip-objects", "--ids", "66,77"],
        ]
        for argv in cases:
            res = self.run_cli("bambu_lan.py", *argv)
            self.assertEqual(res.returncode, 2, f"Expected exit 2 for {argv}, got {res.returncode}")
            data = json.loads(res.stdout)
            self.assertTrue(data["dry_run"])
            self.assertFalse(data["sent"])
            self.assertIn("payload", data)
            if argv[0] == "skip-objects":
                self.assertEqual(data["payload"]["print"]["obj_list"], [66, 77])
                self.assertIn("identify_id", data["reason"])

    def test_config_and_env_loading_and_placeholder_rejection(self):
        # Reject placeholder example config
        with self.assertRaises(bambu_lan.BambuError):
            bambu_lan.load_config(config_path=ROOT / "printers.example.json", env={})

        # Env var loading
        cfg = bambu_lan.load_config(
            env={"BAMBU_IP": "printer.local", "BAMBU_SERIAL": "SN0000000000001", "BAMBU_ACCESS_CODE": "12345678"}
        )
        self.assertEqual(cfg.ip, "printer.local")
        self.assertEqual(cfg.serial, "SN0000000000001")
        self.assertEqual(bambu_lan.redact("err with 12345678 inside", cfg.access_code), "err with **** inside")

        # Multi-printer config selection
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "printers.json"
            pfile.write_text(
                json.dumps(
                    {
                        "default": "a1",
                        "printers": {
                            "a1": {
                                "model": "A1",
                                "ip": "a1.local",
                                "serial": "SN_A1_000000001",
                                "access_code": "11112222",
                                "camera": "tls6000",
                            },
                            "h2d": {
                                "model": "H2D",
                                "ip": "h2d.local",
                                "serial": "SN_H2D_00000002",
                                "access_code": "33334444",
                                "camera": "rtsp",
                                "url_scheme": "ftp://{name}",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            c_default = bambu_lan.load_config(config_path=pfile, env={})
            self.assertEqual(c_default.model, "A1")
            c_upper = bambu_lan.load_config(config_path=pfile, printer_name="A1", env={})
            self.assertEqual(c_upper.model, "A1")
            self.assertEqual(c_upper.ip, "a1.local")
            c_h2d = bambu_lan.load_config(config_path=pfile, printer_name="H2D", env={})
            self.assertEqual(c_h2d.camera, "rtsp")
            self.assertEqual(c_h2d.url_scheme, "ftp://{name}")

            # Auto-discovered ./printers.json in cwd respects printer_name (e.g. watch_print --printer p1s)
            old_cwd = Path.cwd()
            try:
                import os as _os
                _os.chdir(tmp)
                c_auto = bambu_lan.load_config(printer_name="H2D", env={})
                self.assertEqual(c_auto.ip, "h2d.local")
                self.assertEqual(c_auto.name, "h2d")
            finally:
                _os.chdir(old_cwd)

    def test_watch_print_layer_ranges_tracker_capture_and_alert_hook(self):
        self.assertEqual(
            watch_print.parse_layer_ranges("1-3,10,90%-100%", total_layers=100),
            {1, 2, 3, 10, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100},
        )

        # Tracker alerts: normal -> layer stall -> finish
        tr = watch_print.WatchTracker(expected_job="job_a", total_layers=50)
        evs, stop = tr.evaluate_sample({"subtask_name": "job_a", "gcode_state": "RUNNING", "layer_num": 10, "total_layer_num": 50, "mc_remaining_time": 40})
        self.assertEqual((evs, stop), ([], False))
        evs, stop = tr.evaluate_sample({"subtask_name": "job_a", "gcode_state": "RUNNING", "layer_num": 10, "total_layer_num": 50, "mc_remaining_time": 34})
        self.assertEqual((evs, stop), ([], False))
        evs, stop = tr.evaluate_sample({"subtask_name": "job_a", "gcode_state": "RUNNING", "layer_num": 10, "total_layer_num": 50, "mc_remaining_time": 28})
        self.assertEqual(evs[0][0], "layer_stall")
        self.assertFalse(stop)

        evs, stop = tr.evaluate_sample({"subtask_name": "job_a", "gcode_state": "FINISH", "layer_num": 50, "total_layer_num": 50, "mc_percent": 100})
        self.assertEqual(evs[0][0], "finish")
        self.assertTrue(stop)

        # Job switch & lost contact
        tr2 = watch_print.WatchTracker(expected_job="job_a")
        evs, stop = tr2.evaluate_sample({"subtask_name": "other_job", "gcode_state": "RUNNING", "layer_num": 1})
        self.assertEqual(evs[0][0], "job_changed")
        self.assertTrue(stop)

        self.assertIsNone(tr2.record_miss("timeout"))
        self.assertIsNone(tr2.record_miss("timeout"))
        self.assertEqual(tr2.record_miss("timeout")[0], "lost_contact")

        # capture_once writes previous_print.py-compatible runs/<ts>/status.json + <printer>.jpg
        cfg = bambu_lan.PrinterConfig(ip="printer.local", serial="SERIAL123456789", access_code="abcd1234")
        with tempfile.TemporaryDirectory() as tmp:
            wdir = Path(tmp) / "watch"
            fake_jpg = b"\xff\xd8" + (b"\x01" * 1500) + b"\xff\xd9"

            def fake_status(_cfg, **_kw):
                return {
                    "observed_utc": "2026-12-31T08:00:00Z",
                    "subtask_name": "job_a",
                    "gcode_state": "FINISH",
                    "mc_percent": 100,
                    "layer_num": 50,
                    "total_layer_num": 50,
                    "print_error": 0,
                    "hms": [],
                }

            def fake_cam(_cfg, out_path: Path, **_kw):
                out_path.write_bytes(fake_jpg)
                return {"ok": True, "out": str(out_path), "bytes": len(fake_jpg)}

            run_dir, st = watch_print.capture_once(
                cfg, wdir, "A1", status_fn=fake_status, camera_fn=fake_cam
            )
            self.assertTrue(st["camera_ok"])
            self.assertTrue((run_dir / "A1.jpg").is_file())
            saved = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["A1"]["subtask_name"], "job_a")
            self.assertTrue(saved["A1"]["camera_ok"])

            # Alert hook receives BAMBU_ALERT_* env vars AND safely shell-quotes {event}/{message}
            marker = Path(tmp) / "alert.txt"
            watch_print.run_alert_hook(
                f'printf "%s|%s" "$BAMBU_ALERT_EVENT" "$BAMBU_ALERT_STATE" > "{marker}"',
                "finish",
                "done",
                st,
            )
            self.assertEqual(marker.read_text(encoding="utf-8"), "finish|FINISH")

            pwn_file = Path(tmp) / "should_not_exist"
            quoted_out = Path(tmp) / "quoted.txt"
            tricky_msg = f"job '$(touch {pwn_file})'; echo bad"
            watch_print.run_alert_hook(
                f'printf "%s|%s" {{event}} {{message}} > "{quoted_out}"',
                "job_changed",
                tricky_msg,
                st,
            )
            self.assertFalse(pwn_file.exists())
            self.assertEqual(quoted_out.read_text(encoding="utf-8"), f"job_changed|{tricky_msg}")

            # watch_print.main respects --printer against auto-discovered ./printers.json
            (Path(tmp) / "printers.json").write_text(
                json.dumps(
                    {
                        "default": "a1",
                        "printers": {
                            "a1": {"model": "A1", "ip": "a1.local", "serial": "SN_A1_000000001", "access_code": "11112222"},
                            "p1s": {"model": "P1S", "ip": "p1s.local", "serial": "SN_P1S_00000002", "access_code": "33334444"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            seen = {}
            orig_capture = watch_print.capture_once

            def stub_capture(c, wd, pk, **_kw):
                seen["ip"] = c.ip
                seen["name"] = c.name
                seen["key"] = pk
                return wd, {"observed_utc": "2026-12-31T08:00:00Z", "gcode_state": "IDLE", "camera_ok": True}

            old_cwd = Path.cwd()
            try:
                import os as _os
                from unittest import mock as _mock
                _os.chdir(tmp)
                watch_print.capture_once = stub_capture
                clean_env = {k: v for k, v in _os.environ.items() if not k.startswith("BAMBU_")}
                with _mock.patch.dict(_os.environ, clean_env, clear=True):
                    buf_out = io.StringIO()
                    with _mock.patch("sys.stdout", buf_out):
                        rc = watch_print.main(["--watch-dir", str(Path(tmp) / "w2"), "--printer", "P1S", "--once", "--json"])
                self.assertEqual(rc, 0)
                jout = json.loads(buf_out.getvalue())
                self.assertTrue(jout["ok"])
                self.assertEqual(jout["printer"], "P1S")
            finally:
                watch_print.capture_once = orig_capture
                _os.chdir(old_cwd)
            self.assertEqual(seen, {"ip": "p1s.local", "name": "p1s", "key": "P1S"})


if __name__ == "__main__":
    unittest.main()

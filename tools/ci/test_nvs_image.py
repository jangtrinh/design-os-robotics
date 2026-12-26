#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""NVS image editing and the write gate of `robotctl.py optimize`.

Every image here is synthetic and nothing touches a serial port: the one function that would start esptool is
replaced by a recorder.

usage: python3 tools/ci/test_nvs_image.py
"""
import argparse
import binascii
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import robotctl  # noqa: E402

ACTIVE, FULL, FREEING = 0xFFFFFFFE, 0xFFFFFFFC, 0xFFFFFFF8
BLANK_PAGE = b"\xff" * 4096
ERASED = object()  # a slot whose entry the device has already deleted


def crc(data: bytes) -> int:
    return binascii.crc32(data, 0xFFFFFFFF) & 0xFFFFFFFF


def entry(ns: int, typ: int, key: str, data: bytes, span: int = 1) -> bytes:
    ent = bytearray(32)
    ent[0:4] = bytes([ns, typ, span, 0xFF])
    ent[8:24] = key.encode().ljust(16, b"\0")
    ent[24:32] = data
    ent[4:8] = struct.pack("<I", crc(bytes(ent[0:4] + ent[8:32])))
    return bytes(ent)


def i32(ns: int, key: str, val: int) -> list:
    return [entry(ns, 0x14, key, struct.pack("<i", val) + b"\xff" * 4)]


def u8(ns: int, key: str, val: int) -> list:
    return [entry(ns, 0x01, key, bytes([val]) + b"\xff" * 7)]


def text(ns: int, key: str, val: str) -> list:
    raw = val.encode() + b"\0"
    slots = (len(raw) + 31) // 32
    padded = raw.ljust(slots * 32, b"\xff")
    head = entry(ns, 0x21, key, struct.pack("<HHI", len(raw), 0xFFFF, crc(raw)), 1 + slots)
    return [head] + [padded[i * 32 : i * 32 + 32] for i in range(slots)]


def page(state: int, seq: int, slots: list) -> bytes:
    assert len(slots) <= 126
    head = bytearray(b"\xff" * 32)
    head[0:9] = struct.pack("<IIB", state, seq, 0xFE)
    head[28:32] = struct.pack("<I", crc(bytes(head[4:28])))
    bitmap = bytearray(b"\xff" * 32)
    body = b""
    for i, slot in enumerate(slots):
        bits = 0b11 if slot is ERASED else 0b01
        bitmap[i // 4] &= ~(bits << ((i % 4) * 2)) & 0xFF
        body += i32(3, "stale", 0)[0] if slot is ERASED else slot
    return bytes(head + bitmap) + body.ljust(126 * 32, b"\xff")


NAMESPACES = ["config", "lcd_cfg", "wifi", "display", "mqtt", "audio"]
NS = {"config": 2, "lcd_cfg": 5, "wifi": 6, "display": 8, "mqtt": 9, "audio": 11}


def namespaces(ids: dict) -> list:
    return [slot for name in NAMESPACES for slot in u8(0, name, ids[name])]


def pad(slots: list, upto: int, ns: int, tag: str) -> list:
    return slots + [i32(ns, f"{tag}{n}", n)[0] for n in range(len(slots), upto)]


def later_dump(ids: dict = NS) -> bytes:
    """The same board after normal use: changed settings moved to newer slots, their old slots erased or reused."""
    p0 = pad(namespaces(ids), 113, ids["lcd_cfg"], "a")
    p0 += i32(ids["lcd_cfg"], "backlight", 80)  # slot 113
    p0 += i32(ids["mqtt"], "port", 8883)  # slot 114
    p1 = pad(text(ids["mqtt"], "host", "broker.example"), 2, ids["lcd_cfg"], "b")
    p1 += text(ids["display"], "theme", "light")  # slots 2 and 3
    p1 = pad(p1, 17, ids["lcd_cfg"], "b") + [ERASED]  # slot 17
    p1 = pad(p1, 31, ids["lcd_cfg"], "b") + u8(ids["mqtt"], "tls", 7)  # slot 31
    p2 = i32(ids["lcd_cfg"], "u_wch", 1) + i32(ids["lcd_cfg"], "p_bat", 17) + i32(ids["lcd_cfg"], "p_chg", 38)
    p2 += u8(ids["wifi"], "pypass_device", 0) + text(ids["wifi"], "ssid", "HomeNet")
    p2 += text(ids["wifi"], "password", "example-pass") + i32(ids["audio"], "output_volume", 60)
    p2 += u8(ids["config"], "enable_weather", 0)
    return page(FULL, 0, p0) + page(FULL, 1, p1) + page(ACTIVE, 2, p2) + BLANK_PAGE


def values(image: bytes) -> dict:
    return {f"{ns}.{k}": m["value"] for ns, items in robotctl.parse_nvs(image).items() for k, m in items.items()}


class OptimizeCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.base, self.out = self.dir / "base.bin", self.dir / "out.bin"
        self.calls: list = []
        for patch in (
            mock.patch.object(robotctl.subprocess, "run", side_effect=self._record),
            mock.patch.object(robotctl.time, "sleep"),
            mock.patch.dict(os.environ, {"MOCHI_RUNTIME_DIR": tmp.name}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _record(self, cmd, **_kw):
        self.calls.append(cmd)
        return argparse.Namespace(returncode=0)

    def optimize(self, image: bytes, *extra: str, tty: bool = False, answer: str = "") -> tuple:
        """Run `robotctl.py optimize` in this process; returns (exit code, everything printed)."""
        self.base.write_bytes(image)
        argv = ["robotctl.py", "optimize", "--base-nvs", str(self.base), "--out", str(self.out), *extra]
        printed = io.StringIO()
        stdin = mock.Mock(wraps=io.StringIO(answer + "\n"))
        stdin.isatty.return_value = tty
        code = 0
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", stdin):
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                try:
                    robotctl.main()
                except SystemExit as exc:
                    code = exc.code or 0
        return code, printed.getvalue()


class EditTest(OptimizeCase):
    def assert_only_asked_changes(self, image: bytes) -> None:
        code, printed = self.optimize(image)
        self.assertEqual(code, 0, printed)
        before, after = values(image), values(self.out.read_bytes())
        wanted = {
            "lcd_cfg.p_bat": -1, "lcd_cfg.p_chg": -1, "lcd_cfg.u_wch": 0, "wifi.pypass_device": 1,
            "lcd_cfg.snd_wake": 1, "lcd_cfg.mic_gain": 10, "lcd_cfg.vad_mode": 0, "audio.output_volume": 85,
            "display.theme": "dark", "config.enable_weather": 1, "config.led_visualizer": 1, "config.thumb_song": 1,
        }  # fmt: skip
        self.assertEqual({**before, **wanted}, after)

    def test_settings_that_moved_to_another_slot_are_followed(self) -> None:
        self.assert_only_asked_changes(later_dump())

    def test_namespace_numbers_come_from_the_dump(self) -> None:
        self.assert_only_asked_changes(later_dump(dict(zip(NAMESPACES, (3, 1, 2, 6, 5, 4)))))

    def test_new_settings_go_to_the_page_the_device_is_writing(self) -> None:
        self.optimize(later_dump())
        for key in ("snd_wake", "mic_gain", "vad_mode"):
            self.assertEqual(robotctl.parse_nvs(self.out.read_bytes())["lcd_cfg"][key]["page"], 2, key)

    def test_no_key_is_stored_twice(self) -> None:
        self.optimize(later_dump())
        out = self.out.read_bytes()
        self.assertEqual(out.count(b"enable_weather\0"), 1)

    def test_every_live_copy_of_a_setting_is_updated(self) -> None:
        tail = i32(NS["lcd_cfg"], "p_bat", 17) + i32(NS["lcd_cfg"], "p_chg", 38) + text(NS["display"], "theme", "light")
        p2 = later_dump()[2 * 4096 : 3 * 4096]
        image = page(FULL, 0, namespaces(NS) + tail) + page(FULL, 1, tail) + p2[:4] + p2[4:] + BLANK_PAGE
        code, printed = self.optimize(image)
        self.assertEqual(code, 0, printed)
        live = [e for _, _, e in robotctl.iter_nvs_entries(self.out.read_bytes()) if e[8:24].rstrip(b"\0") == b"p_bat"]
        self.assertEqual([struct.unpack_from("<i", e, 24)[0] for e in live], [-1, -1, -1])
        self.assertEqual(self.out.read_bytes().count(b"light\0"), 0)

    def test_numbers_out_of_range_are_refused(self) -> None:
        for args in (("--volume", "3000000000"), ("--pypass-device", "256"), ("--pypass-device", "-1")):
            with self.subTest(args):
                self.assert_refused(self.optimize(later_dump(), *args), "range")

    def test_wifi_strings(self) -> None:
        code, printed = self.optimize(later_dump(), "--ssid", "NewNet", "--password", "another-pass")
        self.assertEqual(code, 0, printed)
        after = values(self.out.read_bytes())
        self.assertEqual((after["wifi.ssid"], after["wifi.password"]), ("NewNet", "another-pass"))

    def test_string_that_does_not_fit_is_refused(self) -> None:
        self.assert_refused(self.optimize(later_dump(), "--password", "x" * 40), "password")

    def assert_refused(self, result: tuple, needle: str) -> None:
        code, printed = result
        self.assertEqual(code, 2, printed)
        self.assertIn(needle, printed)
        self.assertNotIn("Traceback", printed)
        self.assertFalse(self.out.exists(), "an image was written")

    def test_damaged_or_foreign_dumps_are_refused(self) -> None:
        good = later_dump()
        flipped = bytearray(good)
        flipped[64 + 32 * 20 + 25] ^= 0xFF
        payload = bytearray(good)
        payload[4096 + 64 + 32] ^= 0xFF  # inside the text of mqtt.host
        half_erased = bytearray(good)
        half_erased[4096 + 32] &= 0b11110011  # the slot that holds that text is marked as deleted
        being_freed = page(FREEING, 0, namespaces(NS)) + good[4096:]
        no_setting = page(ACTIVE, 0, namespaces(NS) + text(8, "theme", "light")) + BLANK_PAGE * 3
        for name, image, needle in (
            ("empty", b"", "size"),
            ("cut short", good[:5000], "size"),
            ("one page", good[:4096], "size"),
            ("blank flash", BLANK_PAGE * 4, "blank"),
            ("not an NVS dump", bytes(range(256)) * 64, "page 0"),
            ("damaged entry", bytes(flipped), "checksum"),
            ("damaged text", bytes(payload), "checksum"),
            ("text partly deleted", bytes(half_erased), "damaged"),
            ("read while the device was moving a page", being_freed, "again"),
            ("setting missing", no_setting, "p_bat"),
        ):
            with self.subTest(name):
                self.assert_refused(self.optimize(image), needle)

    def test_the_dump_itself_is_never_overwritten(self) -> None:
        image = later_dump()
        code, printed = self.optimize(image, "--out", str(self.base))
        self.assertEqual((code, self.base.read_bytes() == image), (2, True), printed)


class StatusTest(OptimizeCase):
    SECRETS = {
        "wifi": {"password": "wifi-pass-example", "password1": "wifi-second-example"},
        "mqtt": {"password": "mqtt-pass-example"},
        "display": {"token": "ws-token-example", "api_key": "key-example", "hub_url": "wss://hub.example/mcp?token=url-token-example",
                    "feed_url": "https://bot:url-pass-example@feed.example/x"},
    }

    def status(self, *extra: str) -> str:
        slots = pad(namespaces(NS), 20, NS["lcd_cfg"], "a") + text(NS["wifi"], "ssid", "HomeNet")
        for ns, items in self.SECRETS.items():
            for key, val in items.items():
                slots += text(NS[ns], key, val)
        slots += text(NS["mqtt"], "token", "") + text(NS["mqtt"], "endpoint", "broker.example")
        slots += u8(NS["wifi"], "pypass_device", 1) + text(NS["display"], "ota_url", "https://ota.example/x?v=2")
        self.base.write_bytes(page(ACTIVE, 0, slots) + BLANK_PAGE * 3)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["robotctl.py", "status", "--nvs", str(self.base), *extra]), \
             contextlib.redirect_stdout(out):
            robotctl.main()
        return out.getvalue()

    def test_passwords_and_tokens_are_hidden(self) -> None:
        shown = self.status()
        for items in self.SECRETS.values():
            for key, val in items.items():
                with self.subTest(key=key):
                    self.assertIn(key, shown)
                    self.assertFalse(val in shown, "the value is on screen")
        self.assertIn("--show-secrets", shown)

    def test_other_settings_stay_readable(self) -> None:
        lines = {ln.split()[0]: ln for ln in self.status().splitlines() if ln.startswith("  ")}
        for key, val in (("ssid", "'HomeNet'"), ("endpoint", "'broker.example'"), ("pypass_device", "= 1 "),
                         ("ota_url", "'https://ota.example/x?v=2'")):
            with self.subTest(key=key):
                self.assertIn(val, lines[key])

    def test_an_empty_secret_shows_as_empty(self) -> None:
        self.assertIn("token              = ''", self.status())

    def test_show_secrets_prints_them(self) -> None:
        shown = self.status("--show-secrets")
        for items in self.SECRETS.values():
            for val in items.values():
                self.assertTrue(val in shown)


class WriteGateTest(OptimizeCase):
    def setUp(self) -> None:
        super().setUp()
        self.port = self.dir / "cu.fake1"
        self.port.touch()

    def flash(self, *extra: str, port: str = "", image: bytes = b"", **kw) -> tuple:
        return self.optimize(image or later_dump(), "--flash", "--port", port or str(self.port), *extra, **kw)

    def test_needs_an_explicit_yes(self) -> None:
        for name, kw in (
            ("script without --yes", {}),
            ("person says no", {"tty": True, "answer": "n"}),
            ("person presses return", {"tty": True, "answer": ""}),
        ):
            with self.subTest(name):
                code, printed = self.flash(**kw)
                self.assertEqual((code, self.calls), (2, []), printed)

    def test_writes_once_after_confirmation(self) -> None:
        for name, extra, kw in (("--yes", ["--yes"], {}), ("typed yes", [], {"tty": True, "answer": "yes"})):
            with self.subTest(name):
                self.calls.clear()
                code, printed = self.flash(*extra, **kw)
                self.assertEqual((code, len(self.calls)), (0, 1), printed)
                cmd = self.calls[0]
                self.assertEqual(cmd[cmd.index("--port") + 1], str(self.port))
                self.assertEqual(cmd[-3:], ["write-flash", "0x9000", str(self.out)])
                self.assertEqual(cmd[cmd.index("--chip") + 1], "esp32s3")

    def test_port_must_match_exactly_one_device(self) -> None:
        pattern = str(self.dir / "cu.fake*")
        self.assertEqual(self.flash("--yes", port=pattern)[0], 0)
        self.assertEqual(self.calls[0][self.calls[0].index("--port") + 1], str(self.port))
        self.calls.clear()
        (self.dir / "cu.fake2").touch()
        for name, port in (("two boards", pattern), ("none", str(self.dir / "nope*")), ("gone", "/nonexistent/port")):
            with self.subTest(name):
                code, printed = self.flash("--yes", port=port)
                self.assertEqual((code, self.calls), (2, []), printed)

    def test_image_must_fill_the_partition_exactly(self) -> None:
        whole = later_dump()
        for name, image in (("reaches otadata", whole + BLANK_PAGE), ("leaves an old page behind", whole[: 3 * 4096])):
            with self.subTest(name):
                code, printed = self.flash("--yes", image=image)
                self.assertEqual((code, self.calls), (2, []), printed)

    def test_the_serial_supervisor_is_told_to_let_go(self) -> None:
        held = []
        supervisor = robotctl.load_serial_supervisor()
        with mock.patch.object(robotctl.subprocess, "run", side_effect=lambda *a, **k: held.append(supervisor.is_flash_lock_held())):
            self.flash("--yes")
        self.assertEqual((held, supervisor.is_flash_lock_held()), ([True], False))


if __name__ == "__main__":
    unittest.main()

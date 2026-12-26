#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""Asset packs for the 0xAA0000 partition: what is accepted as input and what may be written out.

The packs are small synthetic ones built here; no device dump and no board is needed.

usage: python3 tools/ci/test_asset_pack.py
"""
import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import robotctl  # noqa: E402

EMOTIONS = ["neutral", "happy", "robot_2"]


def model(size: int = 64) -> bytes:
    """One model holding one file, in the srmodels.bin layout: count, name, file count, (file name, offset, size)."""
    head = struct.pack("<I32sI32sII", 1, b"wn9_demo", 1, b"wn9_data", 80, size)
    return head + b"\x07" * size


def pack(files: dict, checksum: int | None = None, tail: bytes = b"") -> bytes:
    table, data = b"", b""
    for name, payload in files.items():
        table += struct.pack("<32sIIHH", name.encode(), len(payload), len(data), 0, 0)
        data += b"ZZ" + payload
    body = table + data
    real = sum(body) & 0xFFFF
    return struct.pack("<III", len(files), real if checksum is None else checksum, len(body)) + body + tail


def base_files() -> dict:
    skin = {"text_color": "#000000", "background_color": "#ffffff"}
    index = {
        "hide_subtitle": True,
        "skin": {"light": dict(skin), "dark": dict(skin)},
        "emoji_collection": [{"name": n, "file": f"emoji_{n}.gif"} for n in EMOTIONS],
    }
    files = {"srmodels.bin": model(), "font_demo.bin": b"F" * 400, "index.json": json.dumps(index).encode()}
    files.update({f"emoji_{n}.gif": b"GIF89a" + n.encode() for n in EMOTIONS})
    files.update({"background_dark.raw": b"H" * 28 + b"\0" * 8, "background_light.raw": b"H" * 28 + b"\0" * 8})
    return files


GOOD = pack(base_files(), tail=b"\xff" * 500)  # a partition dump is longer than the pack inside it


def with_index(**changes) -> bytes:
    files = base_files()
    index = {**json.loads(files["index.json"]), **changes}
    files["index.json"] = json.dumps({k: v for k, v in index.items() if v is not None}).encode()
    return pack(files)


def damaged() -> dict:
    font = GOOD.index(b"F" * 400) + 200
    without_index = {k: v for k, v in base_files().items() if k != "index.json"}
    return {
        "empty": b"",
        "cut short": GOOD[:700],
        "a byte changed in the font": GOOD[:font] + b"\x00" + GOOD[font + 1 :],
        "not a pack": bytes(range(256)) * 40,
        "no index.json": pack(without_index),
        "face name is a number": with_index(emoji_collection=[{"name": "happy", "file": 123}]),
        "face name is a list": with_index(emoji_collection=[{"name": "happy", "file": []}]),
        "face list is text": with_index(emoji_collection="happy"),
        "wake-word model is cut short": pack({**base_files(), "srmodels.bin": model()[:-10]}),
        "wake-word model is a text file": pack({**base_files(), "srmodels.bin": b"hello\n"}),
    }


class PackCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.out = self.dir / "out.bin"

    def file(self, name: str, data: bytes) -> str:
        (self.dir / name).write_bytes(data)
        return str(self.dir / name)


class PackerTest(PackCase):
    def cook(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(TOOLS / "cook-procedural-avatar.py"), "--out-dir", str(self.dir / "gifs")]
        env = {k: v for k, v in os.environ.items() if k not in ("ARTIFACT_DIR", "ROBOT_PROFILE_DIR")}
        return subprocess.run([*cmd, "--out-bin", str(self.out), *args], capture_output=True, text=True, env=env)

    def assert_refused(self, run: subprocess.CompletedProcess, needle: str = "error:") -> None:
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn(needle, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertFalse(self.out.exists(), "a pack was written")

    def test_good_dump_is_packed_and_checks_out(self) -> None:
        run = self.cook("--base-bin", self.file("base.bin", GOOD), "--srmodels-bin", self.file("model.bin", model(90)))
        self.assertEqual(run.returncode, 0, run.stderr)
        check = subprocess.run([sys.executable, str(TOOLS / "mmap_assets.py"), str(self.out)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_damaged_dump_is_refused(self) -> None:
        for name, data in damaged().items():
            with self.subTest(name):
                self.assert_refused(self.cook("--base-bin", self.file("base.bin", data)), "base.bin")

    def test_dump_without_colours_is_refused(self) -> None:
        self.assert_refused(self.cook("--base-bin", self.file("base.bin", with_index(skin=None))), "skin")
        self.assertFalse((self.dir / "gifs").exists(), "faces were rendered first")

    def test_wrong_inputs_are_refused(self) -> None:
        base = ["--base-bin", self.file("base.bin", GOOD)]
        for name, args in (
            ("missing model", ["--srmodels-bin", "/nonexistent/model.bin"]),
            ("text file as model", ["--srmodels-bin", self.file("notes.txt", b"hello\n")]),
            ("model cut short", ["--srmodels-bin", self.file("model.bin", model()[:-10])]),
            ("model without files", ["--srmodels-bin", self.file("none.bin", struct.pack("<I32sI", 1, b"wn9_demo", 0))]),
            ("zeros as model", ["--srmodels-bin", self.file("zeros.bin", struct.pack("<I", 1) + bytes(80))]),
            ("missing genome", ["--genome-json", "/nonexistent/genome.json"]),
            ("partition past the end of flash", ["--partition-bytes", str(0x560000 + 1)]),
            ("negative reserve", ["--reserve-bytes", "-5"]),
        ):
            with self.subTest(name):
                self.assert_refused(self.cook(*base, *args))

    def test_pack_that_does_not_fit_is_not_written(self) -> None:
        run = self.cook("--base-bin", self.file("base.bin", GOOD), "--partition-bytes", "200000")
        self.assertEqual((run.returncode, self.out.exists()), (3, False), run.stderr)


class CheckerTest(PackCase):
    def check(self, data: bytes, *args: str) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(TOOLS / "mmap_assets.py"), self.file("pack.bin", data), *args]
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_reports_damage_and_size(self) -> None:
        self.assertEqual(self.check(GOOD).returncode, 0)
        for name, data in {**damaged(), "wrong checksum": pack(base_files(), checksum=1)}.items():
            with self.subTest(name):
                run = self.check(data)
                self.assertEqual((run.returncode, "Traceback" in run.stderr), (1, False), run.stderr)
        self.assertEqual(self.check(GOOD, "--partition-bytes", "1000").returncode, 1)

    def test_missing_file(self) -> None:
        run = subprocess.run([sys.executable, str(TOOLS / "mmap_assets.py"), "/nonexistent.bin"], capture_output=True, text=True)
        self.assertEqual((run.returncode, "Traceback" in run.stderr), (2, False), run.stderr)

    def test_health_audit_shows_a_damaged_pack_as_failed(self) -> None:
        for name, data in {"good": GOOD, **damaged()}.items():
            with self.subTest(name):
                audit = robotctl.audit_profile_and_theme(self.dir / "no-nvs.bin", Path(self.file("theme.bin", data)))
                rows = {label: ok for label, ok, _ in audit["checks"]}
                self.assertEqual(rows["Procedural Mochi-21 Assets"], name == "good")


class FullScreenCookerTest(PackCase):
    def build(self, base_320: bytes, faces_240: bytes) -> None:
        spec = importlib.util.spec_from_file_location("cook_assets", TOOLS / "cook-assets-and-nvs.py")
        cooker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cooker)
        args = Path(self.file("320.bin", base_320)), Path(self.file("240.bin", faces_240)), self.out
        with mock.patch("builtins.print"):
            cooker.build_fullvien_240x320(*args)

    def test_builds_from_good_packs_only(self) -> None:
        files = base_files()
        files["font_puhui_deepseek_20_4.bin"] = files.pop("font_demo.bin")
        good = pack(files)
        self.build(good, good)
        self.assertTrue(self.out.exists())
        self.out.unlink()
        big = pack({**files, "emoji_happy.gif": b"G" * 0x560000})
        for name, packs in {"damaged base": (good[:900], good), "damaged faces": (good, good[:900]), "too big": (good, big),
                            "no colours": (pack({**files, "index.json": b'{"emoji_collection": []}'}), good)}.items():
            with self.subTest(name):
                with self.assertRaises(SystemExit) as stop:
                    self.build(*packs)
                self.assertEqual((stop.exception.code not in (0, None), self.out.exists()), (True, False))


if __name__ == "__main__":
    unittest.main()

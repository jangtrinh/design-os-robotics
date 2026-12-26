#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""
Cook full-screen 240x320 esp_mmap_assets binary + HUD-enabled NVS image for RoBot.5320 (ESP32-S3 N16R8).
"""
import argparse
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import robotctl  # noqa: E402
from mmap_assets import PARTITION_BYTES, RESERVE_BYTES, AssetPackError, check_pack, check_skin  # noqa: E402


def load_pack(path: Path, needs: tuple = ()) -> dict:
    """Read a pack, or exit. `needs` names the files the build takes from it besides index.json."""
    try:
        files, index = check_pack(path.read_bytes())
        if needs:
            check_skin(index)
        for name in needs:
            if name not in files:
                raise AssetPackError(f"{name} is missing")
        return files
    except (OSError, AssetPackError) as exc:
        sys.exit(f"error: {path}: {getattr(exc, 'strerror', None) or exc}. Nothing was written.")


def build_fullvien_240x320(
    base_320_path: Path,
    fullvien_240_path: Path,
    out_path: Path,
) -> None:
    files320 = load_pack(base_320_path, ("background_dark.raw", "font_puhui_deepseek_20_4.bin", "srmodels.bin"))
    files240 = load_pack(fullvien_240_path)
    ordered_names = list(files240)

    raw_hdr = files320["background_dark.raw"][0][:28]
    black_raw_320 = raw_hdr + (b"\x00" * (240 * 320 * 2))

    idx_obj = json.loads(files320["index.json"][0].decode("utf-8"))
    idx_obj["hide_subtitle"] = True
    idx_obj["skin"]["light"]["text_color"] = "#ffffff"
    idx_obj["skin"]["light"]["background_color"] = "#000000"
    idx_obj["skin"]["dark"]["text_color"] = "#ffffff"
    idx_obj["skin"]["dark"]["background_color"] = "#000000"
    if not any(e.get("name") == "robot_2" for e in idx_obj["emoji_collection"]):
        idx_obj["emoji_collection"].append({"name": "robot_2", "file": "emoji_f6e81fd7.gif"})
    new_index_bytes = json.dumps(idx_obj, indent=2).encode("utf-8")

    out_entries = []
    for name in ordered_names:
        if name.startswith("font_"):
            out_entries.append(("font_puhui_deepseek_20_4.bin", files320["font_puhui_deepseek_20_4.bin"][0], 0, 0))
        elif name == "srmodels.bin":
            out_entries.append(("srmodels.bin", files320["srmodels.bin"][0], 0, 0))
        elif name.endswith(".gif"):
            payload, w, h = files240[name]
            out_entries.append((name, payload, w, h))
        elif name == "index.json":
            out_entries.append(("index.json", new_index_bytes, 0, 0))
        elif name in ("background_dark.raw", "background_light.raw"):
            out_entries.append((name, black_raw_320, 0, 0))
        else:
            print(f"warning: {name} from {fullvien_240_path.name} is not carried over", file=sys.stderr)

    table_buf = bytearray()
    data_buf = bytearray()
    cur_off = 0
    for name, payload, w, h in out_entries:
        name_b = name.encode("utf-8")[:31].ljust(32, b"\x00")
        table_buf += name_b + struct.pack("<IIHH", len(payload), cur_off, w, h)
        data_buf += b"ZZ" + payload
        cur_off += 2 + len(payload)

    body = bytes(table_buf + data_buf)
    checksum = sum(body) & 0xFFFF
    header = struct.pack("<III", len(out_entries), checksum, len(body))
    size, limit = len(header) + len(body), PARTITION_BYTES - RESERVE_BYTES
    if size > limit:
        sys.exit(f"error: the pack is {size:,d} bytes, the partition takes {limit:,d}. Nothing was written.")
    robotctl.write_atomic(out_path, header + body)
    print(f"Built {out_path} ({len(header) + len(body)} bytes, checksum=0x{checksum:04x})")


def patch_nvs_hud(nvs_in: Path, nvs_out: Path, p_bat: int = -1, p_chg: int = -1) -> None:
    """Patch p_bat and p_chg in NVS lcd_cfg.

    Note: On RB5320XZ78AI (2.8" TFT ST7789), the TP4056 module is wired power-only
    (OUT+/OUT- -> 5V0/GND) with NO ADC voltage divider wire to ESP32-S3 GPIO pins.
    Setting p_bat=17 reads 0V on GPIO 17 (ADC2_CH6) and permanently reports 0% battery.
    Keep p_bat=-1, p_chg=-1 unless a hardware voltage divider is soldered.
    """
    robotctl.require_nvs_dump(nvs_in)
    nvs = bytearray(nvs_in.read_bytes())
    try:
        robotctl.check_nvs_image(nvs)
        robotctl.set_nvs_int(nvs, "lcd_cfg", "p_bat", p_bat)
        robotctl.set_nvs_int(nvs, "lcd_cfg", "p_chg", p_chg)
    except robotctl.NvsError as exc:
        sys.exit(f"error: {nvs_in}: {exc}. {nvs_out.name} was not written.")
    robotctl.write_atomic(nvs_out, nvs)
    print(f"Wrote {nvs_out} ({len(nvs)} bytes, p_bat={p_bat}, p_chg={p_chg})")


if __name__ == "__main__":
    argparse.ArgumentParser(
        description="Cook the full-screen 240x320 assets image and the HUD-enabled NVS image. "
        "Reads the base images from themes/ and profiles/ (your own local dumps, git-ignored) and takes no options."
    ).parse_args()
    build_fullvien_240x320(
        ROOT / "themes/mochi-240x320.bin",
        ROOT / "themes/mochi-fullvien-240x240.bin",
        ROOT / "themes/mochi-fullvien-240x320.bin",
    )
    patch_nvs_hud(
        ROOT / "profiles/example-esp32s3-n16r8/partitions/03-nvs-0x009000.bin",
        ROOT / "profiles/example-esp32s3-n16r8/nvs-hud-enabled.bin",
    )

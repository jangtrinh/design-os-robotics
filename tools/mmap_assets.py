#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""
mmap_assets.py — Read and check an esp_mmap_assets pack (the 0xAA0000 partition) before it is reused or flashed.

Layout: 12-byte header (file count, checksum, body length), 44-byte file table entries (32-byte name, size, offset,
width, height), then the payloads, each behind a "ZZ" marker. The checksum is the byte sum of the body, 16 bits.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

PARTITION_BYTES = 0x560000  # 0xAA0000 up to the end of a 16 MB flash
RESERVE_BYTES = 16_384
HEADER, ENTRY = 12, 44


class AssetPackError(ValueError):
    """The bytes are not a whole, undamaged asset pack."""


def checksum(body: bytes) -> int:
    return sum(body) & 0xFFFF


def read_pack(data: bytes) -> dict[str, tuple[bytes, int, int]]:
    """Return name -> (payload, width, height) in table order, or raise AssetPackError."""
    if len(data) < HEADER:
        raise AssetPackError(f"only {len(data)} bytes, shorter than the header")
    count, stored, length = struct.unpack_from("<III", data)
    table_end = HEADER + count * ENTRY
    if count == 0 or table_end > HEADER + length:
        raise AssetPackError("the header does not describe an asset pack")
    if HEADER + length > len(data):
        raise AssetPackError(f"cut short: the header announces {HEADER + length:,d} bytes, the file has {len(data):,d}")
    body = data[HEADER : HEADER + length]
    if checksum(body) != stored:
        raise AssetPackError(f"checksum is 0x{checksum(body):04x}, the header says 0x{stored:04x}")
    files: dict[str, tuple[bytes, int, int]] = {}
    for i in range(count):
        raw_name, size, offset, width, height = struct.unpack_from("<32sIIHH", data, HEADER + i * ENTRY)
        name = raw_name.split(b"\x00", 1)[0].decode("utf-8", "replace")
        start = table_end + offset
        if start + 2 + size > HEADER + length or data[start : start + 2] != b"ZZ":
            raise AssetPackError(f"file {i} ({name!r}) points outside the pack")
        if not name or name in files:
            raise AssetPackError(f"file {i} has an empty or repeated name ({name!r})")
        files[name] = (data[start + 2 : start + 2 + size], width, height)
    return files


def read_index(files: dict[str, tuple[bytes, int, int]]) -> dict:
    """Return the parsed index.json after checking that every face it lists is in the pack."""
    if "index.json" not in files:
        raise AssetPackError("index.json is missing")
    try:
        index = json.loads(files["index.json"][0].rstrip(b"\x00").decode("utf-8"))
        faces = [item["file"] for item in index["emoji_collection"]]
        if not all(isinstance(face, str) for face in faces):
            raise TypeError
    except (ValueError, KeyError, TypeError) as exc:
        raise AssetPackError(f"index.json is not readable ({type(exc).__name__})") from exc
    missing = sorted({face for face in faces if face not in files})
    if missing:
        raise AssetPackError(f"index.json lists faces that are not in the pack: {', '.join(missing)}")
    return index


def check_skin(index: dict) -> None:
    """Raise AssetPackError unless index.json has the light and dark colours that the packers rewrite."""
    skin = index.get("skin")
    if not isinstance(skin, dict) or not all(isinstance(skin.get(k), dict) for k in ("light", "dark")):
        raise AssetPackError("index.json has no light and dark skin")


def check_models(data: bytes) -> None:
    """Raise AssetPackError unless `data` is a whole ESP-SR model file (srmodels.bin)."""
    try:
        (models,), pos = struct.unpack_from("<I", data), 4
        if not 1 <= models <= 64:
            raise AssetPackError("this is not an ESP-SR model file")
        for _ in range(models):
            name, count = struct.unpack_from("<32sI", data, pos)
            if not name.strip(b"\x00") or count == 0:
                raise AssetPackError("this is not an ESP-SR model file")
            pos += 36
            for _ in range(count):
                _, offset, size = struct.unpack_from("<32sII", data, pos)
                pos += 40
                if offset + size > len(data):
                    raise AssetPackError("the ESP-SR model file is cut short")
    except struct.error as exc:
        raise AssetPackError("this is not a whole ESP-SR model file") from exc


def check_pack(data: bytes) -> tuple[dict[str, tuple[bytes, int, int]], dict]:
    """Check a finished pack and everything in it; return its files and its index."""
    files = read_pack(data)
    index = read_index(files)
    if "srmodels.bin" in files:
        check_models(files["srmodels.bin"][0])
    return files, index


def main() -> int:
    ap = argparse.ArgumentParser(description="Check an esp_mmap_assets pack before flashing it to 0xAA0000. Reads only.")
    ap.add_argument("pack", type=Path)
    ap.add_argument("--partition-bytes", type=int, default=PARTITION_BYTES, help="partition size (default: %(default)s)")
    args = ap.parse_args()
    try:
        data = args.pack.read_bytes()
    except OSError as exc:
        print(f"error: cannot read {args.pack}: {exc.strerror}", file=sys.stderr)
        return 2
    try:
        files, index = check_pack(data)
        if len(data) > args.partition_bytes:
            raise AssetPackError(f"{len(data):,d} bytes do not fit the partition of {args.partition_bytes:,d}")
    except AssetPackError as exc:
        print(f"FAIL  {args.pack.name}: {exc}. Do not flash it.", file=sys.stderr)
        return 1
    print(
        f"OK  {args.pack.name}: {len(files)} files, {len({e['file'] for e in index['emoji_collection']})} face GIFs, {len(data):,d} bytes, "
        f"checksum 0x{struct.unpack_from('<I', data, 4)[0]:04x}, {args.partition_bytes - len(data):,d} bytes free"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

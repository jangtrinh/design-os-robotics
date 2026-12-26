#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""
robotctl.py — Complete CLI Mastery & Optimization Toolkit for RoBot.5320 (ESP32-S3 N16R8)
Supports:
  - Inspecting & decoding all active NVS namespaces/keys (wifi, lcd_cfg, config, display, audio, mqtt, websocket)
  - Editing a copy of your NVS dump by setting name, with valid ESP-IDF CRC32 (`optimize`)
  - Writing that image back to one board after a confirmation (`optimize --flash`)
"""
import argparse
import binascii
import fcntl
import glob
import importlib.util
import json
import os
import re
import select
import socket
import ssl
import subprocess
import struct
import sys
import termios
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from mmap_assets import AssetPackError, check_pack  # noqa: E402

PROFILE_DIR = ROOT / os.environ.get("ROBOT_PROFILE_DIR", "profiles/example-esp32s3-n16r8")
DEFAULT_NVS = PROFILE_DIR / "nvs-hud-enabled.bin"
ORIG_NVS = PROFILE_DIR / "partitions/03-nvs-0x009000.bin"
DEFAULT_THEME = ROOT / "themes/procedural-mochi-fullvien-240x320.bin"
ANY_BOARD = "/dev/cu.usbmodem*"
DEFAULT_PORT = os.environ.get("ESPPORT", "").strip() or ANY_BOARD
ROBOT_MAC_FULL = os.environ.get("ROBOT_MAC", "aa:bb:cc:dd:ee:ff").lower()
ROBOT_MAC_FRAG = ROBOT_MAC_FULL.replace(":0", ":")
ROBOT_LAN_IP = os.environ.get("ROBOT_IP", "")


NVS_OFFSET = 0x9000
NVS_PARTITION_BYTES = 0x4000  # otadata starts at 0xD000 (see CONTEXT.md)
NVS_PAGE = 4096
PAGE_UNINIT, PAGE_ACTIVE = 0xFFFFFFFF, 0xFFFFFFFE
PAGE_FULL, PAGE_FREEING = 0xFFFFFFFC, 0xFFFFFFF8
SLOT_WRITTEN, SLOT_EMPTY = 0x2, 0x3
U8, I32, TEXT = 0x01, 0x14, 0x21
WITH_PAYLOAD = (TEXT, 0x41, 0x42)  # text and blobs: the slots after the entry hold the data


class NvsError(ValueError):
    """The NVS image cannot be edited safely. Nothing has been written when this is raised."""


def nvs_crc32(ent_32: bytes) -> int:
    return binascii.crc32(ent_32[0:4] + ent_32[8:32], 0xFFFFFFFF) & 0xFFFFFFFF


def _page_state(nvs: bytes, page: int) -> int:
    return struct.unpack_from("<I", nvs, page * NVS_PAGE)[0]


def _slot_state(nvs: bytes, page: int, slot: int) -> int:
    return (nvs[page * NVS_PAGE + 32 + slot // 4] >> ((slot % 4) * 2)) & 0x3


def _slot_offset(page: int, slot: int) -> int:
    return page * NVS_PAGE + 64 + slot * 32


def iter_nvs_entries(nvs: bytes):
    """Yield (page, slot, 32-byte entry) for every live entry, oldest page first, so the last match is the newest."""
    pages = [p for p in range(len(nvs) // NVS_PAGE) if _page_state(nvs, p) != PAGE_UNINIT]
    for p in sorted(pages, key=lambda p: struct.unpack_from("<I", nvs, p * NVS_PAGE + 4)[0]):
        i = 0
        while i < 126:
            if _slot_state(nvs, p, i) != SLOT_WRITTEN:
                i += 1
                continue
            ent = bytes(nvs[_slot_offset(p, i) : _slot_offset(p, i) + 32])
            yield p, i, ent
            i += max(1, ent[2])


def _entry_key(ent: bytes) -> str:
    return ent[8:24].split(b"\x00", 1)[0].decode("utf-8", "replace")


def nvs_namespaces(nvs: bytes) -> dict[int, str]:
    """Namespace number -> name. The device hands the numbers out in creation order, so they differ between boards."""
    return {ent[24]: _entry_key(ent) for _, _, ent in iter_nvs_entries(nvs) if ent[0] == 0 and ent[1] == U8}


def parse_nvs(nvs_bytes: bytes) -> dict:
    namespaces = nvs_namespaces(nvs_bytes)
    result: dict = {}
    numbers = {U8: "<B", 0x11: "<b", 0x02: "<H", 0x12: "<h", 0x04: "<I", I32: "<i"}
    for p, i, ent in iter_nvs_entries(nvs_bytes):
        ns, typ, span = ent[:3]
        if ns == 0 and typ == U8:
            result.setdefault(_entry_key(ent), {})
            continue
        if typ in numbers:
            val = struct.unpack_from(numbers[typ], ent, 24)[0]
        elif typ == TEXT and span > 1:
            str_len = struct.unpack_from("<H", ent, 24)[0]
            raw = nvs_bytes[_slot_offset(p, i + 1) : _slot_offset(p, i + span)]
            val = raw[: max(0, str_len - 1)].decode("utf-8", "replace")
        else:
            val = f"<type=0x{typ:02x} span={span}>"
        result.setdefault(namespaces.get(ns, f"ns_{ns}"), {})[_entry_key(ent)] = {
            "value": val,
            "page": p,
            "slot": i,
            "ns": ns,
            "type": f"0x{typ:02x}",
            "span": span,
        }
    return result


def check_nvs_image(nvs: bytes) -> None:
    """Raise NvsError unless `nvs` is a whole, undamaged NVS partition."""
    if len(nvs) < 3 * NVS_PAGE or len(nvs) % NVS_PAGE:
        raise NvsError(f"size is {len(nvs):,d} bytes; an NVS partition is at least 3 whole pages of {NVS_PAGE:,d} bytes")
    for p in range(len(nvs) // NVS_PAGE):
        state = _page_state(nvs, p)
        head = nvs[p * NVS_PAGE : p * NVS_PAGE + 32]
        head_crc = binascii.crc32(head[4:28], 0xFFFFFFFF) & 0xFFFFFFFF
        if state == PAGE_FREEING:
            raise NvsError(f"the device was moving page {p} when this was read; restart the board and read the partition again")
        if state not in (PAGE_UNINIT, PAGE_ACTIVE, PAGE_FULL) or (state != PAGE_UNINIT and head_crc != struct.unpack_from("<I", head, 28)[0]):
            raise NvsError(f"page {p} has no valid NVS page header; the dump is damaged or is not an NVS partition")
    if all(_page_state(nvs, p) == PAGE_UNINIT for p in range(len(nvs) // NVS_PAGE)):
        raise NvsError("the partition is blank (no page was ever written)")
    for p, i, ent in iter_nvs_entries(nvs):
        if ent[2] == 0 or i + ent[2] > 126 or nvs_crc32(ent) != struct.unpack_from("<I", ent, 4)[0]:
            raise NvsError(f"entry checksum is wrong at page {p}, slot {i}; the dump is damaged")
        if any(_slot_state(nvs, p, s) != SLOT_WRITTEN for s in range(i + 1, i + ent[2])):
            raise NvsError(f"the value at page {p}, slot {i} is partly deleted; the dump is damaged")
        if ent[1] in WITH_PAYLOAD:
            size, _, stored = struct.unpack_from("<HHI", ent, 24)
            payload = nvs[_slot_offset(p, i + 1) : _slot_offset(p, i + 1) + size]
            if size > (ent[2] - 1) * 32 or binascii.crc32(payload, 0xFFFFFFFF) & 0xFFFFFFFF != stored:
                raise NvsError(f"value checksum is wrong at page {p}, slot {i}; the dump is damaged")


def _find_entries(nvs: bytes, namespace: str, key: str) -> tuple[int, list[tuple[int, int, bytes]]]:
    """Return (namespace number, every live copy of the key). A power cut can leave more than one copy."""
    ids = [n for n, name in nvs_namespaces(nvs).items() if name == namespace]
    if not ids:
        raise NvsError(f"namespace {namespace!r} is not in this dump, so it does not come from the supported firmware")
    hits = [(p, i, ent) for p, i, ent in iter_nvs_entries(nvs) if ent[0] == ids[0] and _entry_key(ent) == key]
    return ids[0], hits


def _put_entry(nvs: bytearray, page: int, slot: int, ent: bytearray) -> None:
    ent[4:8] = struct.pack("<I", nvs_crc32(bytes(ent)))
    nvs[_slot_offset(page, slot) : _slot_offset(page, slot) + 32] = ent


def set_nvs_int(nvs: bytearray, namespace: str, key: str, val: int, typ: int = I32, create: bool = False) -> None:
    """Set an integer setting wherever the dump holds it. With `create`, add it to the active page when it is absent."""
    ns_id, hits = _find_entries(nvs, namespace, key)
    low, high = (-(1 << 31), (1 << 31) - 1) if typ == I32 else (0, 0xFF)
    if not low <= val <= high:
        raise NvsError(f"{val} is out of range for {namespace}.{key} ({low} to {high})")
    data = struct.pack("<i", val) if typ == I32 else bytes([val]) + b"\xff" * 7
    for page, slot, old in hits:
        if old[1] != typ:
            raise NvsError(f"{namespace}.{key} has type 0x{old[1]:02x} in this dump, expected 0x{typ:02x}")
        ent = bytearray(old)
        ent[24 : 24 + len(data)] = data
        _put_entry(nvs, page, slot, ent)
    if hits:
        return
    if not create:
        raise NvsError(f"setting {namespace}.{key} is not in this dump, so it does not come from the supported firmware")
    for page in range(len(nvs) // NVS_PAGE):
        if _page_state(nvs, page) != PAGE_ACTIVE:
            continue
        for slot in range(126):
            if _slot_state(nvs, page, slot) == SLOT_EMPTY:
                nvs[page * NVS_PAGE + 32 + slot // 4] &= ~(1 << ((slot % 4) * 2)) & 0xFF
                ent = bytearray([ns_id, typ, 1, 0xFF]) + bytes(4) + key.encode("utf-8")[:15].ljust(16, b"\x00")
                _put_entry(nvs, page, slot, ent + data.ljust(8, b"\xff"))
                return
    raise NvsError(f"no free slot in the active page for {namespace}.{key}")


def set_nvs_text(nvs: bytearray, namespace: str, key: str, new_str: str) -> None:
    """Replace a string in place. The new text must need as many 32-byte slots as the old one."""
    _, hits = _find_entries(nvs, namespace, key)
    if not hits or any(old[1] != TEXT for _, _, old in hits):
        raise NvsError(f"text setting {namespace}.{key} is not in this dump, so there is nothing to replace")
    raw = new_str.encode("utf-8") + b"\x00"
    for page, slot, old in hits:
        room = (old[2] - 1) * 32
        if not room - 32 < len(raw) <= room:
            raise NvsError(f"new {namespace}.{key} must be {room - 32} to {room - 1} bytes long to replace the stored text in place")
        ent = bytearray(old)
        ent[24:32] = struct.pack("<HHI", len(raw), 0xFFFF, binascii.crc32(raw, 0xFFFFFFFF) & 0xFFFFFFFF)
        _put_entry(nvs, page, slot, ent)
        nvs[_slot_offset(page, slot + 1) : _slot_offset(page, slot + old[2])] = raw.ljust(room, b"\xff")


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def require_nvs_dump(path: Path) -> None:
    """Exit with a clear message when the user's own NVS dump is missing (dumps are gitignored, never shipped)."""
    if path.is_file():
        return
    try:
        shown = path.relative_to(ROOT)
    except ValueError:
        shown = path
    print(
        f"error: NVS dump not found: {shown}\n"
        "NVS dumps are gitignored and are not in this repository. Read the partition from your own board first, e.g.\n"
        "  uvx --from esptool esptool --port <PORT> read-flash 0x9000 <partition size from your partition table> "
        f"{ORIG_NVS.relative_to(ROOT) if ORIG_NVS.is_relative_to(ROOT) else ORIG_NVS}\n"
        "or pass another file with --nvs (status) / --base-nvs (optimize).",
        file=sys.stderr,
    )
    sys.exit(2)


SECRET_KEY = re.compile(r"pass|pwd|pswd|psk|pmk|token|secret|api_?key", re.IGNORECASE)
SECRET_URL = re.compile(r"://[^/\s]*@|[?&][^=&]*(?:pass|token|secret|key|sig)[^=&]*=", re.IGNORECASE)


def is_secret(key: str, value) -> bool:
    """Text only: numeric settings such as pypass_device are switches, not passwords."""
    return isinstance(value, str) and value != "" and bool(SECRET_KEY.search(key) or SECRET_URL.search(value))


def cmd_status(args: argparse.Namespace) -> None:
    nvs_path = Path(args.nvs)
    require_nvs_dump(nvs_path)
    parsed = parse_nvs(nvs_path.read_bytes())
    print(f"=== NVS Configuration ({nvs_path.name}) ===")
    hidden = 0
    for ns, items in parsed.items():
        if not items:
            continue
        print(f"\n[{ns}]")
        for k, meta in items.items():
            shown = repr(meta["value"])
            if not args.show_secrets and is_secret(k, meta["value"]):
                shown = "<hidden>"
                hidden += 1
            print(f"  {k:18s} = {shown:38s} (page={meta['page']}, slot={meta['slot']}, type={meta['type']})")
    if hidden:
        print(f"\n{hidden} passwords and tokens are hidden. Add --show-secrets to print them.")


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(2)


def build_optimized_nvs(base: bytes, args: argparse.Namespace) -> bytes:
    check_nvs_image(base)
    nvs = bytearray(base)
    # Battery ADC and charging status pins
    set_nvs_int(nvs, "lcd_cfg", "p_bat", args.p_bat)
    set_nvs_int(nvs, "lcd_cfg", "p_chg", args.p_chg)
    # Chat bubble UI (0 = only the face is shown)
    set_nvs_int(nvs, "lcd_cfg", "u_wch", args.wechat)
    # 0 = unbind to personal xiaozhi.me for Voice Cloning, 1 = shared bypass
    set_nvs_int(nvs, "wifi", "pypass_device", args.pypass_device, typ=U8)
    # Hardware audio & wake-word tuning:
    #   - snd_wake: 1 = upload wake-word audio so AI immediately greets/replies on wake
    #   - mic_gain: for aud_type=0 (INMP441 I2S simplex), right-bit-shift 8..16 (10 = 4x louder than default 12)
    #   - vad_mode: 0 = most sensitive VAD mode (0..3)
    #   - output_volume: speaker volume 0..100 (85 = crisp room-filling output)
    set_nvs_int(nvs, "lcd_cfg", "snd_wake", args.snd_wake, create=True)
    set_nvs_int(nvs, "lcd_cfg", "mic_gain", args.mic_gain, create=True)
    set_nvs_int(nvs, "lcd_cfg", "vad_mode", args.vad_mode, create=True)
    set_nvs_int(nvs, "audio", "output_volume", args.volume, create=True)
    set_nvs_text(nvs, "display", "theme", args.theme)
    # Weather/clock/lunar idle screen, LED music visualizer & song thumbnail
    set_nvs_int(nvs, "config", "enable_weather", 1 if args.enable_weather else 0, typ=U8, create=True)
    set_nvs_int(nvs, "config", "led_visualizer", 1, typ=U8, create=True)
    set_nvs_int(nvs, "config", "thumb_song", 1, typ=U8, create=True)
    if args.ssid:
        set_nvs_text(nvs, "wifi", "ssid", args.ssid)
    if args.password is not None:
        set_nvs_text(nvs, "wifi", "password", args.password)
    return bytes(nvs)


def load_serial_supervisor():
    if "serial_supervisor" not in sys.modules:
        path = ROOT / "tools/mochi-soul-engine/serial_supervisor.py"
        spec = importlib.util.spec_from_file_location("serial_supervisor", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["serial_supervisor"] = module
        spec.loader.exec_module(module)
    return sys.modules["serial_supervisor"]


def matching_ports(port: str) -> list[str]:
    """The devices a name or pattern stands for. A named device that is missing matches nothing."""
    return sorted(glob.glob(port)) or ([port] if os.path.exists(port) else [])


def resolve_flash_port(port: str) -> str:
    found = matching_ports(port)
    if not found:
        fail(f"no board on {port}. Connect it, or name the port with --port. Nothing was flashed.")
    if len(found) > 1:
        fail(f"{len(found)} devices match {port} ({', '.join(found)}). Name one with --port. Nothing was flashed.")
    return found[0]


def confirm_flash(yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        fail("--flash needs a confirmation: add --yes to run it from a script. Nothing was flashed.")
    try:
        answer = input("Type yes to write: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "yes":
        fail("not confirmed. Nothing was flashed.")


def flash_nvs(image: Path, base_nvs: Path, args: argparse.Namespace) -> None:
    size = image.stat().st_size
    if size != NVS_PARTITION_BYTES:
        fail(
            f"the image is {size:,d} bytes but the NVS partition is exactly {NVS_PARTITION_BYTES:,d}. A longer one would "
            "run into otadata at 0xD000, a shorter one would leave old settings behind. Nothing was flashed."
        )
    port = resolve_flash_port(args.port)
    dumped = time.strftime("%Y-%m-%d %H:%M", time.localtime(base_nvs.stat().st_mtime))
    print(
        f"This replaces every saved setting on {port}, Wi-Fi included, "
        f"with {image.name} (built from the dump of {dumped})."
    )
    confirm_flash(args.yes)
    with open(load_serial_supervisor().get_flash_lock_path(), "a") as lock:
        for _ in range(10):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.1)
        else:
            fail("another program is flashing a board. Nothing was flashed.")
        time.sleep(1.0)  # a running studio polls this lock and closes the port within a second
        cmd = [
            "uvx", "--from", "esptool", "esptool", "--chip", "esp32s3",
            "--port", port, "--baud", "921600",
            "write-flash", hex(NVS_OFFSET), str(image),
        ]
        try:
            subprocess.run(cmd, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(
                f"error: flashing failed ({exc}). The settings on the board may be incomplete: "
                f"run it again, or write your dump {base_nvs.name} back to {hex(NVS_OFFSET)}.",
                file=sys.stderr,
            )
            sys.exit(1)


def cmd_optimize(args: argparse.Namespace) -> None:
    base_nvs = Path(args.base_nvs)
    require_nvs_dump(base_nvs)
    out_path = Path(args.out)
    if out_path.resolve() == base_nvs.resolve():
        fail(f"--out is the dump itself ({base_nvs.name}); keep that file as your backup and write to another one")
    try:
        nvs = build_optimized_nvs(base_nvs.read_bytes(), args)
    except NvsError as exc:
        fail(f"{base_nvs.name}: {exc}. Nothing was written.")
    write_atomic(out_path, nvs)
    print(
        f"Optimized NVS saved to {out_path} "
        f"(p_bat={args.p_bat}, p_chg={args.p_chg}, mic_gain={args.mic_gain}, "
        f"vad_mode={args.vad_mode}, snd_wake={args.snd_wake}, volume={args.volume}, "
        f"theme={args.theme})"
    )
    if args.flash:
        flash_nvs(out_path, base_nvs, args)


# ─── Terminal Health Dashboard & Live Telemetry ──────────────────────────────

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_CYAN = "\033[36m"

LOG_RE = re.compile(r"^([IWE])\s*\((\d+)\)\s*([^:]+):\s*(.*)$")
ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def badge(status: str) -> str:
    if status == "OK":
        return f"{ANSI_GREEN}{ANSI_BOLD}[  OK  ]{ANSI_RESET}"
    if status == "WARN":
        return f"{ANSI_YELLOW}{ANSI_BOLD}[ WARN ]{ANSI_RESET}"
    return f"{ANSI_RED}{ANSI_BOLD}[ FAIL ]{ANSI_RESET}"


def fmt_uptime(ms: int) -> str:
    sec = ms // 1000
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}h {m:02d}m {s:02d}s ({ms} ms)"


def probe_usb_and_serial(port: str, listen_sec: float = 0.6, state_cache: dict | None = None) -> dict:
    if state_cache is None:
        state_cache = {}
    found = matching_ports(port)
    if not found:
        reason = "USB cable unplugged" if port == ANY_BOARD else f"no device at {port}"
        return {"connected": False, "port": port, "lines": [], "error": reason}
    target = found[0]

    raw_bytes = b""
    err_msg = None
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(fd)
            # Configure raw 115200 8N1 and clear HUPCL so closing fd never drops DTR or resets ESP32-S3
            attrs[0] = 0
            attrs[1] = 0
            attrs[2] = (attrs[2] & ~(termios.CSIZE | termios.PARENB | termios.CSTOPB | termios.HUPCL)) | termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0
            attrs[4] = termios.B115200
            attrs[5] = termios.B115200
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            t0 = time.time()
            while time.time() - t0 < listen_sec:
                r, _, _ = select.select([fd], [], [], 0.1)
                if r:
                    chunk = os.read(fd, 8192)
                    if chunk:
                        raw_bytes += chunk
        finally:
            os.close(fd)
    except Exception as exc:
        err_msg = f"cannot read {target}: {exc}"

    text = ANSI_STRIP_RE.sub("", raw_bytes.decode("utf-8", "replace"))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    parsed_logs = state_cache.get("recent_logs", [])
    uptime_ms = state_cache.get("uptime_ms")
    app_state = state_cache.get("app_state", "idle / ready")
    warn_count = state_cache.get("warn_count", 0)
    err_count = state_cache.get("err_count", 0)

    for ln in lines:
        m = LOG_RE.match(ln)
        if m:
            lvl, ts_str, tag, msg = m.groups()
            uptime_ms = int(ts_str)
            if lvl == "W":
                warn_count += 1
            elif lvl == "E":
                err_count += 1
            if "STATE:" in msg or "SetDeviceState" in msg or "state" in msg.lower():
                app_state = f"{tag}: {msg[:45]}"
            parsed_logs.append((lvl, uptime_ms, tag.strip(), msg.strip()))
        else:
            clean_ln = "".join(ch for ch in ln if ch.isprintable())
            if len(clean_ln) >= 4 and clean_ln.isascii():
                parsed_logs.append(("I", uptime_ms or 0, "serial", clean_ln[:72]))

    parsed_logs = parsed_logs[-8:]
    state_cache["recent_logs"] = parsed_logs
    state_cache["uptime_ms"] = uptime_ms
    state_cache["app_state"] = app_state
    state_cache["warn_count"] = warn_count
    state_cache["err_count"] = err_count

    return {
        "connected": err_msg is None,
        "port": target,
        "bytes_read": len(raw_bytes),
        "uptime_ms": uptime_ms,
        "app_state": app_state,
        "warn_count": warn_count,
        "err_count": err_count,
        "recent_logs": parsed_logs,
        "error": err_msg,
    }


def _lookup_arp() -> tuple[str | None, str | None]:
    try:
        arp_out = subprocess.check_output(["arp", "-an"], text=True, timeout=2.0)
        for line in arp_out.splitlines():
            low = line.lower()
            if ROBOT_MAC_FRAG in low or ROBOT_MAC_FULL in low:
                m = re.search(r"\((\d+\.\d+\.\d+\.\d+)\)\s+at\s+\S+\s+on\s+(\S+)", line)
                if m:
                    return m.group(1), m.group(2)
    except Exception:
        pass
    return None, None


def probe_lan_network() -> dict:
    ip, iface = _lookup_arp()
    if not ip and ROBOT_LAN_IP:
        # Refresh expired macOS ARP table if ROBOT_IP is configured in environment
        try:
            subprocess.run(["ping", "-c", "1", "-W", "500", ROBOT_LAN_IP], capture_output=True, timeout=1.0)
        except Exception:
            pass
        ip, iface = _lookup_arp()

    if not ip:
        return {"online": False, "ip": None, "iface": None, "rtt_ms": None, "weather_portal": False}

    rtt_ms = None
    ping_ok = False
    try:
        p = subprocess.run(
            ["ping", "-c", "1", "-W", "900", ip],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if p.returncode == 0:
            ping_ok = True
            m = re.search(r"time=([\d.]+)\s*ms", p.stdout)
            if m:
                rtt_ms = float(m.group(1))
    except Exception:
        pass

    # Check if local WeatherServer (:80) is open
    weather_portal = False
    try:
        with socket.create_connection((ip, 80), timeout=0.25):
            weather_portal = True
    except Exception:
        pass

    return {
        "online": ping_ok,
        "ip": ip,
        "iface": iface,
        "rtt_ms": rtt_ms,
        "weather_portal": weather_portal,
    }


def probe_cloud_services() -> list[dict]:
    results = []
    # 1. Tenclass WebSocket AI Host (TCP/TLS 443)
    t0 = time.time()
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("api.tenclass.net", 443), timeout=1.5) as sock:
            with ctx.wrap_socket(sock, server_hostname="api.tenclass.net"):
                ms = (time.time() - t0) * 1000
                results.append({"name": "Xiaozhi AI Voice WS (api.tenclass.net:443)", "ok": True, "detail": f"TLS OK ({ms:.0f} ms)"})
    except Exception as exc:
        results.append({"name": "Xiaozhi AI Voice WS (api.tenclass.net:443)", "ok": False, "detail": str(exc)[:40]})

    # 2. Open-Meteo Weather API (used by idle screen)
    t0 = time.time()
    url = "https://api.open-meteo.com/v1/forecast?latitude=21.0368&longitude=105.8347&current_weather=true"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "RoBot5320-HealthCheck/1.0"})
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            ms = (time.time() - t0) * 1000
            body = json.loads(resp.read().decode("utf-8", "replace"))
            cw = body.get("current_weather", {})
            temp = cw.get("temperature", "?")
            results.append({"name": "Open-Meteo Weather API (Idle Screen)", "ok": True, "detail": f"HTTP {resp.status} ({ms:.0f} ms, {temp}°C)"})
    except urllib.error.HTTPError as he:
        results.append({"name": "Open-Meteo Weather API (Idle Screen)", "ok": False, "detail": f"HTTP {he.code} (transient upstream 503/rate-limit)"})
    except Exception as exc:
        results.append({"name": "Open-Meteo Weather API (Idle Screen)", "ok": False, "detail": str(exc)[:40]})

    return results


def audit_profile_and_theme(nvs_path: Path, theme_path: Path) -> dict:
    nvs_data = parse_nvs(nvs_path.read_bytes()) if nvs_path.exists() else {}
    lcd = nvs_data.get("lcd_cfg", {})
    cfg = nvs_data.get("config", {})
    disp = nvs_data.get("display", {})
    wifi = nvs_data.get("wifi", {})

    p_bat = lcd.get("p_bat", {}).get("value")
    p_chg = lcd.get("p_chg", {}).get("value")
    u_wch = lcd.get("u_wch", {}).get("value")
    theme_mode = disp.get("theme", {}).get("value")
    en_weather = cfg.get("enable_weather", {}).get("value")
    led_vis = cfg.get("led_visualizer", {}).get("value")
    ssid = wifi.get("ssid", {}).get("value", "?")

    theme_ok = False
    hide_subtitle = None
    has_robot2 = False
    n_files = 0
    pack_state = "not built"
    if theme_path.exists():
        try:
            files, idx_json = check_pack(theme_path.read_bytes())
            n_files = len(files)
            hide_subtitle = idx_json.get("hide_subtitle")
            has_robot2 = any(e.get("name") == "robot_2" for e in idx_json["emoji_collection"])
            theme_ok = (hide_subtitle is True) and has_robot2
            pack_state = "OK"
        except AssetPackError as exc:
            pack_state = f"DAMAGED ({exc})"

    checks = [
        ("Battery ADC Guard (RB5320)", p_bat == -1 and p_chg == -1, f"p_bat={p_bat}, p_chg={p_chg} (TP4056 power-only, 0% ghost disabled)"),
        ("Face-Only Mode (No Chat UI)", u_wch == 0 and hide_subtitle is True, f"u_wch={u_wch}, hide_subtitle={hide_subtitle}"),
        ("Procedural Mochi-21 Assets", theme_ok, f"{n_files} assets, pack={pack_state}, robot_2={'OK' if has_robot2 else 'MISSING'}"),
        ("Dark Mode + Idle Weather + LED", theme_mode == "dark" and en_weather == 1 and led_vis == 1, f"theme={theme_mode}, weather={en_weather}, led_vis={led_vis}"),
    ]
    return {"ssid": ssid, "checks": checks}


def render_dashboard(usb: dict, lan: dict, cloud: list[dict], audit: dict, watch_mode: bool = False) -> str:
    out = []
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    out.append(f"{ANSI_BOLD}{ANSI_CYAN}╔══════════════════════════════════════════════════════════════════════════════╗{ANSI_RESET}")
    out.append(f"{ANSI_BOLD}{ANSI_CYAN}║  🤖 ROBOT.5320 HEALTH & TELEMETRY DASHBOARD  •  {now_str}          ║{ANSI_RESET}")
    out.append(f"{ANSI_BOLD}{ANSI_CYAN}╚══════════════════════════════════════════════════════════════════════════════╝{ANSI_RESET}")

    # 1. Hardware & Link Layer
    out.append(f"\n{ANSI_BOLD}1. HARDWARE & NETWORK LINK (Non-Intrusive Probe){ANSI_RESET}")
    usb_st = "OK" if usb["connected"] else "FAIL"
    usb_detail = f"{usb['port']} (passive 115200 8N1, ~HUPCL no-reset)" if usb["connected"] else usb.get("error", "Disconnected")
    out.append(f"  {badge(usb_st)} {'USB-JTAG Serial':28s} : {usb_detail}")

    lan_st = "OK" if lan["online"] else ("WARN" if lan["ip"] else "FAIL")
    if lan["online"]:
        rtt_note = f"{lan['rtt_ms']:.1f} ms (Wi-Fi powersave beacon)" if lan["rtt_ms"] and lan["rtt_ms"] > 100 else f"{lan['rtt_ms'] or 0:.1f} ms"
        lan_detail = f"IP {lan['ip']} ({lan['iface']}) • MAC {ROBOT_MAC_FULL} • RTT {rtt_note}"
    elif lan["ip"]:
        lan_detail = f"ARP cached at {lan['ip']} ({lan['iface']}) • sleeping or unreachable"
    else:
        lan_detail = f"MAC {ROBOT_MAC_FULL} not found in local ARP table"
    out.append(f"  {badge(lan_st)} {'Wi-Fi LAN (' + str(audit['ssid']) + ')':28s} : {lan_detail}")

    up_str = fmt_uptime(usb["uptime_ms"]) if usb.get("uptime_ms") else "Waiting for UART log event (press VOL/BOOT or speak)..."
    out.append(f"  {badge('OK' if usb['connected'] else 'WARN')} {'Runtime Uptime & State':28s} : {up_str} • {usb.get('app_state', 'idle')}")

    # 2. Cloud & Upstream Services
    out.append(f"\n{ANSI_BOLD}2. UPSTREAM AI & WEATHER SERVICES{ANSI_RESET}")
    for c in cloud:
        st = "OK" if c["ok"] else "WARN"
        out.append(f"  {badge(st)} {c['name']:42s} : {c['detail']}")

    # 3. Profile, NVS & Theme Integrity
    out.append(f"\n{ANSI_BOLD}3. NVS & MOCHI FULL-BLEED THEME AUDIT (ota_1: Xiaozhi v2.5.3){ANSI_RESET}")
    for name, ok, detail in audit["checks"]:
        out.append(f"  {badge('OK' if ok else 'FAIL')} {name:34s} : {detail}")

    # 4. Recent UART Logs
    out.append(f"\n{ANSI_BOLD}4. LIVE UART TELEMETRY BUFFER (warn={usb.get('warn_count', 0)}, err={usb.get('err_count', 0)}){ANSI_RESET}")
    logs = usb.get("recent_logs", [])
    if not logs:
        out.append(f"  {ANSI_DIM}(Quiet idle — no new serial log lines emitted in the last window){ANSI_RESET}")
    else:
        for lvl, ts, tag, msg in logs[-6:]:
            c = ANSI_RED if lvl == "E" else (ANSI_YELLOW if lvl == "W" else ANSI_DIM)
            out.append(f"  {c}[{lvl}] ({ts:>8d} ms) {tag:16s}: {msg[:68]}{ANSI_RESET}")

    if watch_mode:
        out.append(f"\n{ANSI_DIM}Press Ctrl+C to exit live dashboard (safe: will NOT reset or interrupt robot).{ANSI_RESET}")
    return "\n".join(out)


def cmd_health(args: argparse.Namespace) -> None:
    if args.port != DEFAULT_PORT and not matching_ports(args.port):
        others = matching_ports(ANY_BOARD)
        fail(f"no device at {args.port}. " + (f"Connected: {', '.join(others)}." if others else "No board is connected."))
    nvs_path = Path(args.nvs)
    theme_path = Path(args.theme_bin)
    state_cache: dict = {}
    audit = audit_profile_and_theme(nvs_path, theme_path)
    cloud = probe_cloud_services()
    last_cloud_ts = time.time()

    if not getattr(args, "watch", False):
        usb = probe_usb_and_serial(args.port, listen_sec=args.listen, state_cache=state_cache)
        lan = probe_lan_network()
        print(render_dashboard(usb, lan, cloud, audit, watch_mode=False))
        return

    try:
        while True:
            if time.time() - last_cloud_ts > 15.0:
                cloud = probe_cloud_services()
                last_cloud_ts = time.time()
            usb = probe_usb_and_serial(args.port, listen_sec=1.0, state_cache=state_cache)
            lan = probe_lan_network()
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.write(render_dashboard(usb, lan, cloud, audit, watch_mode=True) + "\n")
            sys.stdout.flush()
    except KeyboardInterrupt:
        print(f"\n{ANSI_GREEN}Exited dashboard cleanly (robot continues running undisturbed).{ANSI_RESET}")


def main() -> None:
    parser = argparse.ArgumentParser(description="RoBot.5320 Complete Mastery CLI & Health Dashboard")
    sub = parser.add_subparsers(dest="cmd", required=False)

    p_hlth = sub.add_parser("health", help="Quick non-intrusive terminal health check (USB, Wi-Fi LAN, Cloud, NVS/Theme, UART)")
    p_hlth.add_argument("--port", default=DEFAULT_PORT)
    p_hlth.add_argument("--nvs", default=str(DEFAULT_NVS if DEFAULT_NVS.exists() else ORIG_NVS))
    p_hlth.add_argument("--theme-bin", default=str(DEFAULT_THEME))
    p_hlth.add_argument("--listen", type=float, default=0.6, help="Seconds to passively sample UART logs")
    p_hlth.add_argument("-w", "--watch", action="store_true", help="Live auto-refreshing terminal dashboard")
    p_hlth.set_defaults(func=cmd_health)

    p_dash = sub.add_parser("dashboard", help="Live auto-refreshing terminal telemetry dashboard (alias for health --watch)")
    p_dash.add_argument("--port", default=DEFAULT_PORT)
    p_dash.add_argument("--nvs", default=str(DEFAULT_NVS if DEFAULT_NVS.exists() else ORIG_NVS))
    p_dash.add_argument("--theme-bin", default=str(DEFAULT_THEME))
    p_dash.add_argument("--listen", type=float, default=1.0)
    p_dash.set_defaults(func=cmd_health, watch=True)

    p_stat = sub.add_parser("status", help="Decode and display all active NVS settings")
    p_stat.add_argument("--nvs", default=str(DEFAULT_NVS if DEFAULT_NVS.exists() else ORIG_NVS))
    p_stat.add_argument("--show-secrets", action="store_true", help="Print passwords and tokens instead of <hidden>")
    p_stat.set_defaults(func=cmd_status)

    p_opt = sub.add_parser("optimize", help="Build & optionally flash optimized NVS image")
    p_opt.add_argument("--p-bat", type=int, default=-1, help="-1 = disabled (RB5320XZ78AI has no ADC divider wire)")
    p_opt.add_argument("--p-chg", type=int, default=-1, help="-1 = disabled (RB5320XZ78AI has no TP4056 CHRG# wire)")
    p_opt.add_argument("--wechat", type=int, default=0, help="0 = Face only, 1 = WeChat bubble chat UI")
    p_opt.add_argument("--pypass-device", type=int, default=1, help="0 = Unbind to personal xiaozhi.me for Voice Cloning, 1 = Shared seller bypass")
    p_opt.add_argument("--mic-gain", type=int, default=10, help="For aud_type=0 (INMP441 I2S), bit-shift 8..16 (10 = 4x louder than default 12)")
    p_opt.add_argument("--vad-mode", type=int, default=0, help="VAD sensitivity 0..3 (0 = most sensitive)")
    p_opt.add_argument("--snd-wake", type=int, default=1, help="1 = Upload wake-word audio so AI immediately answers on wake")
    p_opt.add_argument("--volume", type=int, default=85, help="Speaker output volume 0..100 (default: 85)")
    p_opt.add_argument("--theme", choices=["dark", "light"], default="dark")
    p_opt.add_argument("--enable-weather", type=int, default=1)
    p_opt.add_argument("--ssid", default=None)
    p_opt.add_argument("--password", default=None)
    p_opt.add_argument("--base-nvs", default=str(ORIG_NVS), help="your own dump of the NVS partition (read only; not shipped in this repo)")
    p_opt.add_argument("--out", default=str(DEFAULT_NVS))
    p_opt.add_argument("--flash", action="store_true", help="Write the image to the board after you confirm")
    p_opt.add_argument("-y", "--yes", action="store_true", help="Confirm --flash without a prompt")
    p_opt.add_argument("--port", default=DEFAULT_PORT)
    p_opt.set_defaults(func=cmd_optimize)

    args = parser.parse_args()
    if not args.cmd:
        args = parser.parse_args(["health"])
    args.func(args)


if __name__ == "__main__":
    main()

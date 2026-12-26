#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""A rescue counts as done only when the board says it started its own firmware.

The state machine is fed recorded UART lines with a clock the test sets; no port is opened.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mochi-soul-engine"))
import serial_supervisor

ROM = ["ESP-ROM:esp32s3-20210327", "Build:Mar 27 2021"]
RUNS = [*ROM, "rst:0x15 (USB_UART_CHIP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)", "SPIWP:0xee"]
DOWNLOAD = [*ROM, "rst:0x15 (USB_UART_CHIP_RESET),boot:0x0 (DOWNLOAD(USB/UART0))", "waiting for download"]


class RescueOutcome(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.fsm = serial_supervisor.WdtRescueFSM(mode="observe", now_fn=lambda: self.now)
        self.fsm.set_external_status(port_present=True, flash_lock_or_flasher=False)

    def rescue(self, *lines: str) -> list[str]:
        """Pulse the reset line, feed what the board prints and return the events that follow."""
        code, _ = self.fsm.request_manual_rescue(confirm=True)
        self.assertEqual(code, 202)
        self.fsm.complete_pulse_io()
        self.fsm.events_emitted.clear()
        for line in lines:
            self.fsm.feed_line(line)
        return [e.kind for e in self.fsm.events_emitted]

    def test_normal_start_is_a_success(self):
        self.assertEqual(self.rescue(*RUNS), ["wdt_rescue_ok"])
        self.assertEqual(self.fsm.state, "COOLDOWN")

    def test_download_mode_is_a_failure(self):
        for lines in (DOWNLOAD, DOWNLOAD[:3], DOWNLOAD[2:], DOWNLOAD[3:]):
            with self.subTest(lines=lines):
                self.setUp()
                events = self.rescue(*lines)
                self.assertEqual(events[:2], ["wdt_rescue_failed", "download_mode"])
                self.assertNotIn("wdt_rescue_ok", events)
                self.assertEqual(self.fsm.state, "DOWNLOAD_MODE")
                self.assertEqual(self.fsm.request_manual_rescue(confirm=True, force=True)[0], 409)

    def test_download_mode_is_reported_once(self):
        self.assertEqual(self.rescue(*DOWNLOAD).count("download_mode"), 1)

    def test_rom_banner_alone_proves_nothing(self):
        self.assertEqual(self.rescue(*ROM), [])
        self.now += 21
        self.fsm.step_clock()
        self.assertEqual([e.kind for e in self.fsm.events_emitted], ["wdt_rescue_failed"])

    def test_uptime_must_come_from_after_the_reset(self):
        self.fsm.feed_line("I (12000) app: idle")
        self.assertEqual(self.rescue("Build:Mar 27 2021", "E (99000) app: still the old run"), [])
        self.fsm.feed_line("I (900) app: started")
        self.assertEqual([e.kind for e in self.fsm.events_emitted], ["wdt_rescue_ok"])


if __name__ == "__main__":
    unittest.main()

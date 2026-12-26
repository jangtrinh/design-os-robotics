#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""A port the user names is the only one that is opened.

The board is a pseudo terminal, and the device search is replaced, so no real serial port is touched.
"""
import contextlib
import glob
import io
import os
import pty
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TOOLS), str(TOOLS / "mochi-soul-engine")]
os.environ.pop("ESPPORT", None)  # robotctl reads its default port when it is imported
import robotctl
import serial_supervisor

WRONG = "/dev/cu.usbmodem-not-there"
real_glob, real_open = glob.glob, os.open


class PortChoice(unittest.TestCase):
    def setUp(self):
        self.master, slave = pty.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)
        self.board = os.ttyname(slave)
        self.boards = [self.board]
        self.opened = []
        for patch in (
            mock.patch.object(glob, "glob", lambda p, **k: self.boards if p == "/dev/cu.usbmodem*" else real_glob(p, **k)),
            mock.patch.object(os, "open", self.open),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def open(self, path, *a, **k):
        self.assertFalse(str(path).startswith("/dev/cu."), "a real port would be opened")
        self.opened.append(str(path))
        return real_open(path, *a, **k)

    def health(self, *argv, cloud=lambda: []) -> tuple[int, str, str]:
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.object(sys, "argv", ["robotctl.py", *argv, "--listen", "0"]), \
             mock.patch.object(robotctl, "probe_cloud_services", cloud), \
             mock.patch.object(robotctl, "probe_lan_network", lambda: {"online": False, "ip": None}), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                robotctl.main()
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def test_probe_never_switches_to_another_board(self):
        usb = robotctl.probe_usb_and_serial(WRONG, listen_sec=0)
        self.assertFalse(usb["connected"])
        self.assertIn(WRONG, usb["error"])
        self.assertEqual(self.opened, [])

    def test_probe_finds_the_board_by_default(self):
        usb = robotctl.probe_usb_and_serial("/dev/cu.usbmodem*", listen_sec=0)
        self.assertEqual((usb["connected"], usb["port"]), (True, self.board))

    def test_a_file_that_is_not_a_port_is_not_a_board(self):
        with tempfile.NamedTemporaryFile() as f:
            usb = robotctl.probe_usb_and_serial(f.name, listen_sec=0)
            self.assertFalse(usb["connected"])
            self.assertIn(f.name, usb["error"])

    def test_health_stops_on_a_wrong_port(self):
        for command in ("health", "dashboard"):
            with self.subTest(command=command):
                code, out, err = self.health(command, "--port", WRONG, cloud=lambda: self.fail("went on to the network"))
                self.assertEqual((code, out), (2, ""))
                self.assertIn(WRONG, err)
                self.assertIn(self.board, err)

    def test_health_stops_when_the_port_from_the_environment_is_missing(self):
        with mock.patch.object(robotctl, "DEFAULT_PORT", WRONG):
            for argv in (["health"], ["dashboard"], ["health", "--port", WRONG]):
                with self.subTest(argv=argv):
                    code, out, err = self.health(*argv, cloud=lambda: self.fail("went on to the network"))
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn(WRONG, err)

    def test_health_reports_when_no_board_is_plugged_in(self):
        self.boards = []
        code, out, _ = self.health("health")
        self.assertEqual(code, 0)
        self.assertIn("USB cable unplugged", out)

    def test_health_reads_the_named_board(self):
        code, out, _ = self.health("health", "--port", self.board)
        self.assertEqual(code, 0)
        self.assertIn(self.board, out)

    def test_studio_watches_only_the_named_board(self):
        find = serial_supervisor.SerialSupervisor._discover_port
        for named, expected in ((None, self.board), (self.board, self.board), ("/dev/cu.usbmodem*", self.board), (WRONG, None)):
            with self.subTest(named=named), mock.patch.dict(os.environ, {"ESPPORT": named} if named else {}):
                self.assertEqual(find(), expected)


if __name__ == "__main__":
    unittest.main()

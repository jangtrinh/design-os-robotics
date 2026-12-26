#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""The studio answers its own page and local clients, on every kind of request.

The hardware probes are replaced, the state database is in memory and the server
takes a free port, so no serial port, network host or user file is touched.
"""
import base64
import contextlib
import dataclasses
import http.client
import io
import json
import os
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mochi-soul-engine"))
import app as studio

JSON = {"Content-Type": "application/json"}


class StudioRequests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for target, name, value in (
            (studio.robotctl, "probe_usb_and_serial", lambda *a, **k: {"connected": False}),
            (studio.robotctl, "probe_lan_network", lambda *a, **k: {"online": False}),
            (studio.serial_supervisor.SerialSupervisor, "_discover_port", staticmethod(lambda: None)),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            cls.addClassCleanup(patch.stop)
        cls.app = app = studio.MochiCompanionApp(in_memory_db=True, start_background_threads=False)
        cls.server = studio.MochiCompanionHTTPServer(("127.0.0.1", 0), app)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def status(self, method: str, path: str, headers: dict, body: str | None = None) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body, headers)
            return conn.getresponse().status
        finally:
            conn.close()

    def post(self, path: str, body) -> tuple[int, dict]:
        """Send a JSON body (text goes out as it is) and return the status and the decoded answer."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", path, body if isinstance(body, str) else json.dumps(body), JSON)
            answer = conn.getresponse()
            return answer.status, json.loads(answer.read(), parse_constant=self.fail)
        finally:
            conn.close()

    def robot(self) -> tuple:
        """Everything a request may change: mood and XP, memories, packets sent, actuators, sensors."""
        a = self.app
        return (dataclasses.asdict(a.soul.state), a.get_recent_memories(1000), len(a.packet_log), a.req_counter,
                dict(a.actuators), a.distance_cm, a.prev_distance_cm, a.audio_rms, a.get_genome_dict()["genome"])

    def assert_refused(self, path: str, body, needle: str = "") -> None:
        before = self.robot()
        status, answer = self.post(path, body)
        self.assertEqual(status, 400)
        self.assertIn(needle, answer["error"])
        self.assertEqual(self.robot(), before, "a refused request changed the robot")

    def upgrade(self, path: str, origin: str | None, host: str | None = None) -> int:
        """Ask for a WebSocket the way a client does and return the status code."""
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host or f'localhost:{self.port}'}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}",
            "Sec-WebSocket-Version: 13",
        ] + ([f"Origin: {origin}"] if origin else [])
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            sock.shutdown(socket.SHUT_WR)
            answer = b"".join(iter(lambda: sock.recv(4096), b""))
            return int(answer.split()[1])

    def test_websocket_origin(self):
        own = f"http://localhost:{self.port}"
        for path in ("/ws", "/xiaozhi/v1/"):
            for origin, expected in ((None, 101), (own, 101), (f"http://127.0.0.1:{self.port}", 101),
                                     ("https://other.example", 403), ("null", 403), ("http://[", 403),
                                     ("http://localhost.other.example", 403)):
                with self.subTest(path=path, origin=origin):
                    self.assertEqual(self.upgrade(path, origin), expected)
        self.assertEqual(self.upgrade("/ws", None, host="other.example"), 403)

    def test_get_host(self):
        for path in ("/", "/api/state", "/api/self", "/api/hud.png", "/ota", "/assets/site.css"):
            for host, expected in ((f"localhost:{self.port}", 200), (f"127.0.0.1:{self.port}", 200),
                                   ("other.example", 403), (f"other.example:{self.port}", 403),
                                   ("localhost.other.example", 403)):
                with self.subTest(path=path, host=host):
                    self.assertEqual(self.status("GET", path, {"Host": host}), expected)

    def test_post_rules_stay(self):
        body = json.dumps({"event_type": "chat_hello"})
        for headers, expected in ((JSON, 200), ({**JSON, "Origin": f"http://127.0.0.1:{self.port}"}, 200),
                                  ({**JSON, "Origin": f"http://localhost:{self.port}"}, 200),
                                  ({"Content-Type": "text/plain"}, 415),
                                  ({**JSON, "Host": "other.example"}, 403),
                                  ({**JSON, "Origin": "https://other.example"}, 403)):
            with self.subTest(headers=headers):
                self.assertEqual(self.status("POST", "/api/interact", headers, body), expected)

    def test_unknown_events_are_refused(self):
        for path, body, needle in (
            ("/api/workspace-event", {"workspace_event": "build_fail"}, "test_fail"),
            ("/api/interact", {"event_type": "git_comit"}, "chat_hello"),
            ("/api/interact", {"event_type": "chat_hello", "emotion": "hapy"}, "happy"),
        ):
            with self.subTest(body=body):
                self.assert_refused(path, body, needle)

    def test_known_events_are_accepted(self):
        for name in studio.WORKSPACE_SYMBIOSIS_TABLE:
            with self.subTest(event=name):
                status, answer = self.post("/api/workspace-event", {"workspace_event": name})
                self.assertEqual((status, answer["ok"], answer["workspace_event"]), (200, True, name))
        for name in ("chat_hello", "feed_knowledge", "gentle_pet"):
            with self.subTest(event=name):
                status, answer = self.post("/api/interact", {"event_type": name})
                self.assertEqual((status, answer["ok"]), (200, True))
        status, answer = self.post("/api/interact", {"emotion": "sleepy"})
        self.assertEqual((status, answer["emotion"]), (200, "sleepy"))

    def test_unknown_event_on_the_command_line(self):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["app.py", "--event", "build_fail"]), \
             mock.patch.object(studio, "MochiCompanionApp", side_effect=AssertionError("the studio was started")), \
             contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            studio.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("git_commit", err.getvalue())


if __name__ == "__main__":
    unittest.main()

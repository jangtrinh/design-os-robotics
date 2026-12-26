#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""The studio answers its own page and local clients, on every kind of request.

The hardware probes are replaced, the state database is in memory and the server
takes a free port, so no serial port, network host or user file is touched.
"""
import base64
import http.client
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
        app = studio.MochiCompanionApp(in_memory_db=True, start_background_threads=False)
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


if __name__ == "__main__":
    unittest.main()

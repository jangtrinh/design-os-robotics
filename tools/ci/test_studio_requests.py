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
import time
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

    def test_values_of_the_wrong_type_are_refused(self):
        rpc = {"jsonrpc": "2.0", "id": 7, "method": "tools/call"}
        cases = [
            ("/api/interact", {"event_type": ["chat_hello"]}, "event_type"),
            ("/api/interact", {"emotion": 5}, "emotion"),
            ("/api/interact", {"emotion": ""}, "emotion"),
            ("/api/interact", {"detail": {"a": 1}}, "detail"),
            ("/api/workspace-event", {"workspace_event": {}}, "workspace_event"),
            ("/api/workspace-event", {"workspace_event": "git_commit", "detail": 5}, "detail"),
            ("/api/reflex", {"distance_cm": "abc"}, "distance_cm"),
            ("/api/reflex", {"distance_cm": True}, "distance_cm"),
            ("/api/reflex", {"distance_cm": 5, "audio_rms": "loud"}, "audio_rms"),
            ("/api/self/ask", {"question": 5}, "question"),
            ("/api/self/mcp-pipe", {"endpoint_url": 5}, "endpoint_url"),
            ("/api/dream", {"dry_run": "false"}, "dry_run"),
            ("/api/watchdog/rescue", {"confirm": "false"}, "confirm"),
            ("/api/watchdog/rescue", {"confirm": True, "force": 1}, "force"),
            ("/api/serial/yield", {"seconds": "abc"}, "seconds"),
            ("/api/mcp", {"tool": 5}, "tool"),
            ("/api/mcp", {"tool": "self.audio_speaker.set_volume", "arguments": [80]}, "arguments"),
            ("/api/mcp", {"tool": "self.audio_speaker.set_volume", "arguments": {"volume": "loud"}}, "volume"),
            ("/api/mcp", {"tool": "self.screen.set_brightness", "arguments": {"brightness": {}}}, "brightness"),
            ("/api/mcp", {"tool": "self.led.set_color", "arguments": {"r": 1, "g": "x", "b": 3}}, "g must"),
            ("/api/mcp", {"tool": "self.screen.preview_image", "arguments": {"url": 5}}, "url"),
            ("/api/mcp", {"tool": "mochi_get_recent_memories", "arguments": {"limit": "all"}}, "limit"),
        ]
        for path, text in (("/api/reflex", '{"distance_cm": NaN}'), ("/api/reflex", '{"audio_rms": 1e999}'),
                           ("/api/reflex", '{"audio_rms": 1' + "0" * 400 + "}"), ("/api/reflex", "[1]"),
                           ("/api/interact", '{"detail": "\\ud800"}'), ("/api/self/ask", '{"question": "\\ud800"}'), ("/api/interact", "{"),
                           ("/api/mcp", '{"tool": "self.Otto.walk", "arguments": {"steps": 1e999}}')):
            cases.append((path, text, "Invalid JSON"))
        for path, body, needle in cases:
            with self.subTest(path=path, body=str(body)[:80]), \
                 mock.patch.object(self.app.supervisor, "request_manual_rescue", side_effect=AssertionError("reset")):
                self.assert_refused(path, body, needle)
        for body, needle in (({**rpc, "params": [1]}, "params"), ({**rpc, "params": {"name": 5}}, "name"), ({**rpc, "method": 5}, "method"),
                             ({**rpc, "params": {"name": "self.led.set_color", "arguments": {"r": "x"}}}, "r must"),
                             ({**rpc, "params": {"name": "mochi_get_recent_memories", "arguments": {"limit": []}}}, "limit")):
            with self.subTest(rpc=body):
                before = self.robot()
                status, answer = self.post("/api/mcp", body)
                self.assertEqual((status, answer["id"], answer["error"]["code"]), (200, 7, -32602))
                self.assertIn(needle, answer["error"]["message"])
                self.assertEqual(self.robot(), before)

    def test_genome_values_of_the_wrong_type_are_refused(self):
        with mock.patch.dict(os.environ, {"MOCHI_DEV": "1"}):
            for genome in ({"curiosity": "high"}, {"affection": True}, {"chronotype_shift": []}):
                with self.subTest(genome=genome):
                    self.assert_refused("/api/genome", {"action": "set", "genome": genome}, next(iter(genome)))
            status, answer = self.post("/api/genome", {"action": "set", "genome": {"curiosity": 0.7}})
            self.assertEqual((status, answer["genome"]["curiosity"]), (200, 0.7))

    def test_values_of_the_right_type_are_accepted(self):
        for path, body, key, expected in (
            ("/api/interact", {"emotion": None, "detail": None}, "ok", True),
            ("/api/reflex", {}, "ok", True),
            ("/api/reflex", {"distance_cm": 65, "audio_rms": 1e308}, "ok", True),
            ("/api/reflex", {"distance_cm": 9000, "audio_rms": None}, "distance_cm", 400.0),
            ("/api/dream", {"dry_run": True}, "ok", True),
            ("/api/serial/yield", {"seconds": 1.5}, "yield_remaining_s", 1.5),
            ("/api/mcp", {"tool": "self.audio_speaker.set_volume", "arguments": {"volume": 40}}, "ok", True),
            ("/api/mcp", {"tool": "self.audio_speaker.set_volume", "arguments": {"volume": None}}, "ok", True),
            ("/api/mcp", {"tool": "self.screen.preview_image", "arguments": {"url": None}}, "ok", True),
            ("/api/mcp", {"tool": "self.led.set_color", "arguments": {"r": None, "g": 2, "b": 3}}, "ok", True),
            ("/api/mcp", {"tool": "mochi_get_recent_memories", "arguments": {"limit": 2.0}}, "ok", True),
            ("/api/interact", '{"detail": "\\ud83d\\ude00"}', "ok", True),
            ("/api/self/ask", {"question": "who are you"}, "ok", True),
        ):
            with self.subTest(path=path, body=str(body)[:80]):
                status, answer = self.post(path, body)
                self.assertEqual((status, answer.get(key)), (200, expected))

    def test_websocket_survives_messages_it_cannot_use(self):
        before = self.robot()
        frames = ("[1, 2]", "5", '{"type": "hello", "x": NaN}', '{"type": ["mcp"]}', '{"type": "chat", "text": 5}',
                  '{"type": "self_query", "question": ["a"]}', '{"type": "mcp", "payload": {"tool": 5}}',
                  '{"type": "mcp", "payload": {"id": 1, "method": "tools/call", "params": [1]}}')
        lines = [
            "GET /ws HTTP/1.1", f"Host: localhost:{self.port}", "Upgrade: websocket", "Connection: Upgrade",
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}", "Sec-WebSocket-Version: 13",
        ]
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head = b""
            while b"\r\n\r\n" not in head:
                head += sock.recv(1)
            studio.self_awareness.ws_recv_frame(sock)  # the greeting
            for text in (*frames, '{"jsonrpc": "2.0", "id": 2, "method": "ping"}'):
                sock.sendall(studio.self_awareness.ws_encode_frame(text, mask=True))
            answers = [json.loads(studio.self_awareness.ws_recv_frame(sock)[1]) for _ in range(2)]
            sock.shutdown(socket.SHUT_WR)
            while sock.recv(4096):
                pass
        self.assertEqual(answers[0]["payload"]["error"]["code"], -32602)
        self.assertEqual((answers[1]["id"], answers[1]["result"]), (2, {}))
        self.assertEqual(self.robot(), before)

    def test_mcp_pipe_survives_messages_it_cannot_use(self):
        near, far = socket.socketpair()
        self.addCleanup(far.close)
        far.settimeout(10)
        call = {"jsonrpc": "2.0", "method": "tools/call"}
        frames = ("not json", "[1]", '{"a": NaN}', '{"tool": 5}', "[" * 100_000,
                  '{"type": "mcp", "payload": {"tool": "self.led.set_color", "arguments": {"r": "x"}}}',
                  json.dumps({**call, "id": 1, "params": {"name": 5}}), json.dumps({**call, "id": 2, "params": [1]}))
        pipe = studio.self_awareness.XiaozhiMcpPipeBridge(self.app, "ws://pipe.example/")
        before = self.robot()
        with mock.patch.object(studio.self_awareness.socket, "create_connection", return_value=near):
            serve = threading.Thread(target=pipe._connect_and_serve_once, daemon=True)
            serve.start()
            while b"\r\n\r\n" not in far.recv(4096):
                pass
            far.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            deadline = time.monotonic() + 10
            while not pipe.connected and time.monotonic() < deadline:  # it drops what arrives with the handshake
                time.sleep(0.005)
            for text in (*frames, '{"tool": "mochi_get_recent_memories"}', '{"jsonrpc": "2.0", "id": 3, "method": "ping"}'):
                far.sendall(studio.self_awareness.ws_encode_frame(text))
            answers = [json.loads(studio.self_awareness.ws_recv_frame(far)[1]) for _ in range(3)]
            self.assertIsNone(pipe.last_tool_called)
            for name in ("mochi_get_homeostasis", "no_such_tool", None):
                far.sendall(studio.self_awareness.ws_encode_frame(json.dumps({**call, "id": 4, "params": {"name": name}})))
                self.assertIn("result", json.loads(studio.self_awareness.ws_recv_frame(far)[1]))
            far.shutdown(socket.SHUT_WR)
            serve.join(10)
        self.assertEqual([a["id"] for a in answers], [1, 2, 3])
        self.assertEqual([a.get("error", {}).get("code") for a in answers], [-32602, -32602, None])
        self.assertEqual(pipe.last_tool_called, "mochi_get_homeostasis")
        self.assertEqual(self.robot()[0], before[0])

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

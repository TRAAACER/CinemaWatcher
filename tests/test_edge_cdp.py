from __future__ import annotations

import json
import socket
import struct
import threading
import time
import unittest
from unittest.mock import Mock

from cinema_watcher.edge_cdp import (
    _LOCAL_OPENER,
    CdpConnection,
    CdpError,
    EdgeBrowser,
    _DocumentStatusTracker,
    _WebSocket,
)


def _ws_server_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    first = (0x80 if fin else 0x00) | opcode
    length = len(payload)
    if length < 126:
        header = bytes((first, length))
    elif length <= 0xFFFF:
        header = bytes((first, 126)) + struct.pack("!H", length)
    else:
        header = bytes((first, 127)) + struct.pack("!Q", length)
    return header + payload


class EdgeBrowserTests(unittest.TestCase):
    def test_stable_dom_wait_returns_before_timeout(self) -> None:
        browser = EdgeBrowser.__new__(EdgeBrowser)
        browser.evaluate = Mock(side_effect=["", "25|12|90", "25|12|90"])
        started = time.monotonic()
        browser._wait_until_stable("expression", timeout_seconds=0.5, stable_seconds=0, poll_seconds=0.001)
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(browser.evaluate.call_count, 3)

    def test_close_page_releases_target_and_connection(self) -> None:
        connection = Mock()
        browser = EdgeBrowser.__new__(EdgeBrowser)
        browser.connection = connection
        browser._target_id = None
        browser.port = None
        browser.close_page()
        connection.call.assert_called_once_with("Page.close", timeout=3)
        connection.close.assert_called_once_with()
        self.assertIsNone(browser.connection)

    def test_document_status_tracker_ignores_iframe_tracks_latest_loader_and_survives_501_events(self) -> None:
        tracker = _DocumentStatusTracker()
        tracker.set_main_navigation("MAIN", "L1")

        # Subframe 403 must NOT override unknown main document status
        tracker.on_event(
            {
                "method": "Network.responseReceived",
                "params": {"type": "Document", "frameId": "IFRAME", "loaderId": "L_IF", "response": {"status": 403}},
            }
        )
        self.assertIsNone(tracker.resolved_status())

        # Old loader 200 followed by new loader 429 on MAIN must resolve to 429
        tracker.on_event(
            {
                "method": "Network.responseReceived",
                "params": {"type": "Document", "frameId": "MAIN", "loaderId": "L1", "response": {"status": 200}},
            }
        )
        tracker.on_event(
            {
                "method": "Network.responseReceived",
                "params": {"type": "Document", "frameId": "MAIN", "loaderId": "L2", "response": {"status": 429}},
            }
        )
        # 600 noisy non-document events must not evict tracked status
        for i in range(600):
            tracker.on_event({"method": "Network.dataReceived", "params": {"requestId": str(i)}})
        self.assertEqual(tracker.resolved_status(), 429)

    def test_render_opens_blank_navigates_once_and_reads_late_status(self) -> None:
        hook_holder: list[object] = []

        class FakeConn:
            def __init__(self) -> None:
                self.calls: list[tuple[str, object]] = []
                self.events: list[dict[str, object]] = []
                self._hook = None

            def set_event_hook(self, hook) -> None:
                self._hook = hook
                hook_holder.append(hook)

            def clear_events(self) -> None:
                self.events.clear()

            def call(self, method: str, params=None, timeout: float = 20.0):
                self.calls.append((method, params))
                if method == "Page.navigate":
                    return {"frameId": "F1", "loaderId": "L1"}
                if method == "Runtime.evaluate":
                    expr = params["expression"]
                    if expr == "document.readyState":
                        return {"result": {"value": "complete"}}
                    # Simulate late responseReceived arriving during final content evaluate
                    if self._hook:
                        self._hook(
                            {
                                "method": "Network.responseReceived",
                                "params": {
                                    "type": "Document",
                                    "frameId": "F1",
                                    "loaderId": "L1",
                                    "response": {"status": 200},
                                },
                            }
                        )
                    return {
                        "result": {
                            "value": {
                                "url": "https://www.maoyan.com/cinema/1",
                                "title": "影院",
                                "text": "ok",
                                "html": "",
                            }
                        }
                    }
                return {}

            def close(self) -> None:
                pass

        conn = FakeConn()
        browser = EdgeBrowser.__new__(EdgeBrowser)
        browser.connection = None
        browser._target_id = None
        browser.port = 9222
        browser.start = Mock()
        browser.close_page = Mock()
        browser._open_blank_target = Mock(return_value=conn)

        page = browser.render("https://www.maoyan.com/cinema/1", settle_seconds=0)
        browser._open_blank_target.assert_called_once_with()
        nav_calls = [c for c in conn.calls if c[0] == "Page.navigate"]
        self.assertEqual(len(nav_calls), 1)
        self.assertEqual(page.status_code, 200)

    def test_websocket_slow_drip_enforces_absolute_deadline(self) -> None:
        client_sock, server_sock = socket.socketpair()
        ws = _WebSocket.__new__(_WebSocket)
        ws._sock = client_sock
        ws._closed = False
        ws._buffer = bytearray()

        frame = _ws_server_frame(0x1, ("x" * 64).encode("utf-8"))

        def drip() -> None:
            try:
                for i in range(0, len(frame), 4):
                    time.sleep(0.05)
                    server_sock.sendall(frame[i : i + 4])
            except OSError:
                pass
            finally:
                server_sock.close()

        sender = threading.Thread(target=drip, daemon=True)
        sender.start()

        started = time.monotonic()
        with self.assertRaises(CdpError):
            ws.recv_text(deadline=started + 0.18)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.45)
        self.assertTrue(ws._closed)
        sender.join(timeout=2)

    def test_websocket_handles_fragmented_utf8_and_interleaved_ping(self) -> None:
        client_sock, server_sock = socket.socketpair()
        ws = _WebSocket.__new__(_WebSocket)
        ws._sock = client_sock
        ws._closed = False
        ws._buffer = bytearray()

        raw_utf8 = "影院排片测试".encode("utf-8")
        part1 = _ws_server_frame(0x1, raw_utf8[:4], fin=False)
        ping = _ws_server_frame(0x9, b"hi", fin=True)
        part2 = _ws_server_frame(0x0, raw_utf8[4:], fin=True)
        server_sock.sendall(part1 + ping + part2)

        text = ws.recv_text(deadline=time.monotonic() + 2.0)
        self.assertEqual(text, "影院排片测试")
        # Verify pong frame was sent back
        pong = server_sock.recv(64)
        self.assertEqual(pong[0], 0x8A)
        ws.close()
        server_sock.close()

    def test_local_cdp_opener_bypasses_system_proxies(self) -> None:
        import http.server
        import os
        import urllib.request
        from unittest.mock import patch

        # ProxyHandler({}) removes all proxy handlers from OpenerDirector
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in _LOCAL_OPENER.handlers))

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/json/version", timeout=3) as resp:
                    self.assertEqual(json.load(resp), {"ok": True})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

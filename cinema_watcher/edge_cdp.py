from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .performance import ProcessJob, apply_low_impact_to_subprocess, external_process_dll_context

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_MESSAGE_BYTES = 32 * 1024 * 1024
# Bypass system/env HTTP proxies for loopback Edge DevTools calls
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BrowserUnavailableError(RuntimeError):
    pass


class CdpError(RuntimeError):
    pass


def find_edge() -> Path:
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which("msedge") or shutil.which("msedge.exe")
    if found:
        return Path(found)
    raise BrowserUnavailableError("未找到 Microsoft Edge，请先安装或更新 Edge。")


def open_edge_window(url: str, profile_dir: Path) -> None:
    """Open a user-visible Edge window with an app-owned clean profile."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    with external_process_dll_context():
        subprocess.Popen(
            [
                str(find_edge()),
                f"--user-data-dir={profile_dir}",
                "--new-window",
                "--no-first-run",
                "--disable-extensions",
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _expected_ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


class _WebSocket:
    """Hardened RFC 6455 client for Edge's localhost DevTools endpoint."""

    def __init__(self, url: str, timeout: float = 15.0):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise CdpError("只允许连接本机 Edge 调试端口。")
        deadline = time.monotonic() + max(0.2, timeout)
        self._sock = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=timeout)
        self._closed = False
        self._buffer = bytearray()
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {parsed.hostname}:{parsed.port or 80}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self._sendall_deadline(request.encode("ascii"), deadline)
            response = self._recv_until(b"\r\n\r\n", deadline)
            header_text = response.decode("iso-8859-1", errors="replace")
            lines = header_text.split("\r\n")
            if not lines or not lines[0].startswith("HTTP/1.1 101"):
                raise CdpError("连接 Edge 调试端口失败（握手未返回 101）。")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            accept = headers.get("sec-websocket-accept", "")
            if accept != _expected_ws_accept(key):
                raise CdpError("连接 Edge 调试端口失败（Sec-WebSocket-Accept 校验不匹配）。")
        except BaseException:
            self._force_close()
            raise

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._force_close()
            raise CdpError("Edge 调试连接超时。")
        return remaining

    def _sendall_deadline(self, data: bytes, deadline: float) -> None:
        view = memoryview(data)
        sent_total = 0
        while sent_total < len(view):
            self._sock.settimeout(self._remaining(deadline))
            try:
                sent = self._sock.send(view[sent_total:])
            except (socket.timeout, TimeoutError) as error:
                self._force_close()
                raise CdpError("向 Edge 发送指令超时。") from error
            except OSError as error:
                self._force_close()
                raise CdpError(f"向 Edge 发送指令失败：{error}") from error
            if sent <= 0:
                self._force_close()
                raise CdpError("Edge 提前关闭了连接。")
            sent_total += sent

    def _recv_until(self, marker: bytes, deadline: float, max_bytes: int = 65536) -> bytes:
        while marker not in self._buffer:
            if len(self._buffer) > max_bytes:
                self._force_close()
                raise CdpError("Edge 握手响应头异常过大。")
            self._sock.settimeout(self._remaining(deadline))
            try:
                part = self._sock.recv(4096)
            except (socket.timeout, TimeoutError) as error:
                self._force_close()
                raise CdpError("等待 Edge 响应超时。") from error
            except OSError as error:
                self._force_close()
                raise CdpError(f"读取 Edge 响应失败：{error}") from error
            if not part:
                self._force_close()
                raise CdpError("Edge 提前关闭了连接。")
            self._buffer.extend(part)
        marker_end = self._buffer.index(marker) + len(marker)
        result = bytes(self._buffer[:marker_end])
        del self._buffer[:marker_end]
        return result

    def _recv_exact(self, size: int, deadline: float) -> bytes:
        while len(self._buffer) < size:
            self._sock.settimeout(self._remaining(deadline))
            try:
                part = self._sock.recv(max(4096, size - len(self._buffer)))
            except (socket.timeout, TimeoutError) as error:
                self._force_close()
                raise CdpError("等待 Edge 数据帧超时。") from error
            except OSError as error:
                self._force_close()
                raise CdpError(f"读取 Edge 数据帧失败：{error}") from error
            if not part:
                self._force_close()
                raise CdpError("Edge 提前关闭了连接。")
            self._buffer.extend(part)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def send_text(self, text: str, deadline: float | None = None) -> None:
        effective_deadline = deadline if deadline is not None else time.monotonic() + 15.0
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        first = 0x81
        length = len(payload)
        if length < 126:
            header = bytes((first, 0x80 | length))
        elif length <= 0xFFFF:
            header = bytes((first, 0x80 | 126)) + struct.pack("!H", length)
        else:
            header = bytes((first, 0x80 | 127)) + struct.pack("!Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._sendall_deadline(header + mask + masked, effective_deadline)

    def recv_text(self, deadline: float | None = None) -> str:
        effective_deadline = deadline if deadline is not None else time.monotonic() + 15.0
        fragments = bytearray()
        in_fragmented_text = False
        while True:
            first, second = self._recv_exact(2, effective_deadline)
            if first & 0x70:
                self._force_close()
                raise CdpError("Edge 返回了非法 WebSocket RSV 标志。")
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            length = second & 0x7F
            if opcode >= 0x8 and (not fin or length > 125):
                self._force_close()
                raise CdpError("Edge 返回了非法 WebSocket 控制帧。")
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2, effective_deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8, effective_deadline))[0]
            if length > _MAX_WS_MESSAGE_BYTES or (len(fragments) + length) > _MAX_WS_MESSAGE_BYTES:
                self._force_close()
                raise CdpError("Edge 返回的页面数据超过安全大小上限。")
            if second & 0x80:
                mask = self._recv_exact(4, effective_deadline)
            else:
                mask = None
            payload = self._recv_exact(length, effective_deadline)
            if mask:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            if opcode == 0x8:
                self._force_close()
                raise CdpError("Edge 已关闭调试页面。")
            if opcode == 0x9:
                self._send_control(0xA, payload[:125], effective_deadline)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                if in_fragmented_text:
                    self._force_close()
                    raise CdpError("Edge 返回了错乱的 WebSocket 分片序列。")
                fragments.extend(payload)
                if fin:
                    try:
                        return fragments.decode("utf-8")
                    except UnicodeDecodeError as error:
                        self._force_close()
                        raise CdpError("Edge 返回了无效 UTF-8 帧。") from error
                in_fragmented_text = True
            elif opcode == 0x0:
                if not in_fragmented_text:
                    self._force_close()
                    raise CdpError("Edge 返回了意外的续传帧。")
                fragments.extend(payload)
                if fin:
                    try:
                        return fragments.decode("utf-8")
                    except UnicodeDecodeError as error:
                        self._force_close()
                        raise CdpError("Edge 返回了无效 UTF-8 帧。") from error
            else:
                # Ignore binary or unknown non-control frames cleanly
                continue

    def _send_control(self, opcode: int, payload: bytes, deadline: float | None = None) -> None:
        effective_deadline = deadline if deadline is not None else time.monotonic() + 3.0
        trimmed = payload[:125]
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(trimmed))
        self._sendall_deadline(bytes((0x80 | opcode, 0x80 | len(trimmed))) + mask + masked, effective_deadline)

    def _force_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._send_control(0x8, b"", time.monotonic() + 1.0)
        except (OSError, CdpError):
            pass
        self._force_close()


class CdpConnection:
    MAX_BUFFERED_EVENTS = 500

    def __init__(self, websocket_url: str, timeout: float = 15.0):
        self._ws = _WebSocket(websocket_url, timeout=timeout)
        self._next_id = 1
        self.events: list[dict[str, Any]] = []
        self._event_hook: Callable[[dict[str, Any]], None] | None = None

    def set_event_hook(self, hook: Callable[[dict[str, Any]], None] | None) -> None:
        self._event_hook = hook

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        call_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": call_id, "method": method}
        if params:
            payload["params"] = params
        deadline = time.monotonic() + max(0.1, timeout)
        self._ws.send_text(json.dumps(payload, ensure_ascii=False), deadline=deadline)
        while True:
            if time.monotonic() >= deadline:
                self._ws.close()
                raise CdpError(f"{method} 执行超时。")
            raw = self._ws.recv_text(deadline=deadline)
            message = json.loads(raw)
            if message.get("id") != call_id:
                if "method" in message:
                    if self._event_hook is not None:
                        self._event_hook(message)
                    self.events.append(message)
                    if len(self.events) > self.MAX_BUFFERED_EVENTS:
                        del self.events[: len(self.events) - self.MAX_BUFFERED_EVENTS]
                continue
            if "error" in message:
                detail = message["error"].get("message", str(message["error"]))
                raise CdpError(f"{method}: {detail}")
            return message.get("result", {})

    def clear_events(self) -> None:
        self.events.clear()

    def close(self) -> None:
        self._ws.close()


class _DocumentStatusTracker:
    """Tracks the final HTTP status code of the main document frame, ignoring iframes and ring-buffer drops."""

    def __init__(self) -> None:
        self.main_frame_id: str | None = None
        self.active_loader_id: str | None = None
        self._status_by_loader: dict[str, int] = {}
        self._latest_main_status: int | None = None

    def set_main_navigation(self, frame_id: str | None, loader_id: str | None) -> None:
        if frame_id:
            self.main_frame_id = frame_id
        if loader_id:
            self.active_loader_id = loader_id

    def on_event(self, event: dict[str, Any]) -> None:
        method = event.get("method")
        params = event.get("params")
        if not isinstance(params, dict):
            return
        if method == "Page.frameNavigated":
            frame = params.get("frame")
            if isinstance(frame, dict):
                fid = str(frame.get("id", "")) or None
                lid = str(frame.get("loaderId", "")) or None
                if self.main_frame_id is None and not frame.get("parentId"):
                    self.main_frame_id = fid
                if fid and fid == self.main_frame_id and lid:
                    self.active_loader_id = lid
            return
        if method == "Network.responseReceived":
            if params.get("type") != "Document":
                return
            frame_id = str(params.get("frameId", "")) or None
            # When main_frame_id is known, NEVER accept a subframe/iframe status as main document status
            if self.main_frame_id is not None and frame_id != self.main_frame_id:
                return
            response = params.get("response")
            if not isinstance(response, dict):
                return
            status = response.get("status")
            if type(status) is not int:
                return
            loader_id = str(params.get("loaderId", "")) or None
            if loader_id:
                self._status_by_loader[loader_id] = status
                # Update latest active loader for the main frame when a newer document response arrives
                self.active_loader_id = loader_id
            self._latest_main_status = status

    def resolved_status(self) -> int | None:
        if self.active_loader_id and self.active_loader_id in self._status_by_loader:
            return self._status_by_loader[self.active_loader_id]
        return self._latest_main_status


@dataclass
class RenderedPage:
    url: str
    title: str
    text: str
    html: str
    status_code: int | None = None


class EdgeBrowser:
    def __init__(self, profile_dir: Path, headless: bool = True):
        self.profile_dir = profile_dir
        self.headless = headless
        self.process: subprocess.Popen[bytes] | None = None
        self._job: ProcessJob | None = None
        self.port: int | None = None
        self.connection: CdpConnection | None = None
        self._target_id: str | None = None
        self.browser_websocket_url: str | None = None
        self._close_lock = threading.Lock()

    def start(self) -> None:
        if self.process and self.process.poll() is None and self.browser_websocket_url:
            return
        self.close()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.port = _free_local_port()
        args = [
            str(find_edge()),
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-default-apps",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-component-update",
            "--disable-breakpad",
            "--disable-notifications",
            "--disable-translate",
            "--disable-features=MediaRouter,OptimizationHints",
            "--mute-audio",
            "--renderer-process-limit=2",
            "--disk-cache-size=33554432",
            "--media-cache-size=8388608",
            "--remote-allow-origins=*",
            "--window-size=1280,1100",
            "about:blank",
        ]
        if self.headless:
            args.insert(1, "--headless=new")
            args.insert(2, "--disable-gpu")
            args.insert(3, "--blink-settings=imagesEnabled=false")
        flags = 0
        if self.headless:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        job = ProcessJob()
        with external_process_dll_context():
            self.process = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        self._job = job
        apply_low_impact_to_subprocess(self.process, job=job)
        deadline = time.monotonic() + 15
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                last_error = RuntimeError(f"Edge 进程已提前退出（退出码 {self.process.returncode}）")
                break
            try:
                version = self._json_get(f"http://127.0.0.1:{self.port}/json/version")
                if version.get("webSocketDebuggerUrl"):
                    self.browser_websocket_url = str(version["webSocketDebuggerUrl"])
                    return
            except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
                last_error = error
            time.sleep(0.2)
        self._terminate_process()
        raise BrowserUnavailableError(f"无法连接 Edge：{last_error}")

    def _json_get(self, url: str, method: str = "GET") -> Any:
        request = urllib.request.Request(url, method=method)
        with _LOCAL_OPENER.open(request, timeout=5) as response:
            return json.load(response)

    def _open_blank_target(self) -> CdpConnection:
        assert self.port is not None
        encoded = urllib.parse.quote("about:blank", safe=":")
        target = self._json_get(f"http://127.0.0.1:{self.port}/json/new?{encoded}", method="PUT")
        self._target_id = str(target.get("id", "")) or None
        return CdpConnection(target["webSocketDebuggerUrl"])

    def close_page(self) -> None:
        connection = self.connection
        target_id = self._target_id
        self.connection = None
        self._target_id = None
        if connection:
            try:
                connection.call("Page.close", timeout=3)
            except (OSError, CdpError):
                pass
            try:
                connection.close()
            except OSError:
                pass
        if target_id and self.port:
            try:
                request = urllib.request.Request(f"http://127.0.0.1:{self.port}/json/close/{target_id}")
                with _LOCAL_OPENER.open(request, timeout=2):
                    pass
            except (OSError, urllib.error.URLError):
                pass

    def _wait_until_stable(
        self,
        expression: str,
        timeout_seconds: float,
        stable_seconds: float,
        poll_seconds: float = 0.25,
    ) -> None:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        last_signature: str | None = None
        stable_since = 0.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                value = self.evaluate(expression, timeout=min(5.0, max(0.25, remaining)))
            except CdpError:
                if time.monotonic() >= deadline:
                    return
                raise
            now = time.monotonic()
            if value is not None and value != "" and value is not False:
                signature = json.dumps(value, ensure_ascii=False, sort_keys=True)
                if signature == last_signature:
                    if now - stable_since >= stable_seconds:
                        return
                else:
                    last_signature = signature
                    stable_since = now
            else:
                last_signature = None
                stable_since = 0.0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(poll_seconds, remaining))

    def render(
        self,
        url: str,
        settle_seconds: float = 6.0,
        ready_expression: str | None = None,
        stable_seconds: float = 0.8,
        capture_html: bool = False,
    ) -> RenderedPage:
        self.start()
        self.close_page()
        self.connection = self._open_blank_target()
        tracker = _DocumentStatusTracker()
        if hasattr(self.connection, "set_event_hook"):
            self.connection.set_event_hook(tracker.on_event)
        self.connection.call("Page.enable", timeout=10)
        self.connection.call("Runtime.enable", timeout=10)
        self.connection.call("Network.enable", timeout=10)
        self.connection.clear_events()

        nav_result = self.connection.call("Page.navigate", {"url": url}, timeout=20)
        error_text = str(nav_result.get("errorText", "")).strip()
        if error_text:
            raise CdpError(f"页面导航失败：{error_text}")
        main_frame_id = str(nav_result.get("frameId", "")) or None
        loader_id = str(nav_result.get("loaderId", "")) or None
        tracker.set_main_navigation(main_frame_id, loader_id)

        # Replay any buffered events if connection didn't use hook (e.g., mock in tests)
        if not hasattr(self.connection, "set_event_hook"):
            for event in getattr(self.connection, "events", []):
                tracker.on_event(event)

        deadline = time.monotonic() + 25
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready = self.evaluate("document.readyState", timeout=min(5.0, max(0.3, remaining)))
            if ready == "complete":
                break
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

        if ready_expression:
            self._wait_until_stable(ready_expression, settle_seconds, stable_seconds)
        elif settle_seconds > 0:
            time.sleep(settle_seconds)

        content_expression = (
            "({url: location.href, title: document.title, "
            "text: document.body ? document.body.innerText : '', "
            "html: document.documentElement ? document.documentElement.outerHTML : ''})"
            if capture_html
            else
            "({url: location.href, title: document.title, "
            "text: document.body ? document.body.innerText.slice(0, 5000) : '', html: ''})"
        )
        value = self.evaluate(content_expression, timeout=15)
        if not isinstance(value, dict):
            raise CdpError("未能读取影院页面内容。")

        # Read status AFTER final evaluate so late responseReceived events are captured
        if not hasattr(self.connection, "set_event_hook"):
            for event in getattr(self.connection, "events", []):
                tracker.on_event(event)
        status_code = tracker.resolved_status()

        return RenderedPage(
            url=str(value.get("url", url)),
            title=str(value.get("title", "")),
            text=str(value.get("text", "")),
            html=str(value.get("html", "")),
            status_code=status_code,
        )

    def evaluate(self, expression: str, timeout: float = 15.0) -> Any:
        if not self.connection:
            raise CdpError("浏览器尚未连接。")
        result = self.connection.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            raise CdpError("页面脚本执行失败。")
        return result.get("result", {}).get("value")

    def _terminate_process(self, graceful_seconds: float = 0.0) -> None:
        process = self.process
        job = self._job
        self.process = None
        self._job = None
        self.port = None
        self.browser_websocket_url = None
        try:
            if process and process.poll() is None and graceful_seconds > 0:
                try:
                    process.wait(timeout=graceful_seconds)
                except subprocess.TimeoutExpired:
                    pass
            if process and process.poll() is None:
                if job is not None:
                    job.terminate(1)
                try:
                    process.terminate()
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            elif job is not None:
                # Ensure any lingering renderer/GPU child processes in this session's Job are cleaned up
                job.terminate(0)
                time.sleep(0.15)
        finally:
            if job is not None:
                job.close()

    def close(self) -> None:
        with self._close_lock:
            self.close_page()
            ws_url = self.browser_websocket_url
            self.browser_websocket_url = None
            graceful = 0.0
            if ws_url:
                browser_connection: CdpConnection | None = None
                try:
                    browser_connection = CdpConnection(ws_url, timeout=4.0)
                    browser_connection.call("Browser.close", timeout=4.0)
                    graceful = 2.5
                except (OSError, CdpError):
                    pass
                finally:
                    if browser_connection is not None:
                        try:
                            browser_connection.close()
                        except OSError:
                            pass
            self._terminate_process(graceful_seconds=graceful)

    def __enter__(self) -> "EdgeBrowser":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

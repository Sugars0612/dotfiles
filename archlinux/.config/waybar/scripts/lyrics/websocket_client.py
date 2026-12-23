"""SPlayer-Next WebSocket 客户端（仅使用标准库）。

协议依据 SPlayer-Next 真实实现：
- URL: ws://127.0.0.1:14558/ws
- 连接成功服务器推送 {"kind":"hello","clients":N}
- 事件消息 {"kind":"event","type":"track|lyric|status|lyricOffset|ended|likeStateChanged", ...}
- 服务器过滤高频 position/fftData 事件，进度需配合 HTTP /api/now-playing 轮询
- 断线后指数退避自动重连
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any, Callable


class WebSocketError(RuntimeError):
    """WebSocket 连接/协议错误。"""


class _Stopped(Exception):
    pass


Callback = Callable[..., None]


class SPlayerWebSocketClient:
    """带自动重连的简单 RFC6455 文本 WebSocket 客户端。"""

    def __init__(
        self,
        url: str = "ws://127.0.0.1:14558/ws",
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_connect: Callable[[], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        reconnect: bool = True,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        connect_timeout: float = 3.0,
        ping_interval: float = 20.0,
    ) -> None:
        self.url = url
        self.on_message = on_message
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self.on_error = on_error
        self.reconnect = reconnect
        self.reconnect_min = reconnect_min
        self.reconnect_max = reconnect_max
        self.connect_timeout = connect_timeout
        self.ping_interval = ping_interval

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._connected = threading.Event()
        self._last_ping = 0.0

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="splayer-ws", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._connected.clear()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    # ---------------------------------------------------------------- 发送
    def send_json(self, payload: dict[str, Any]) -> None:
        self._send_text(json.dumps(payload, ensure_ascii=False))

    def send_text(self, text: str) -> None:
        self._send_text(text)

    def _send_text(self, text: str) -> None:
        with self._send_lock:
            sock = self._sock
            if sock is None or not self._connected.is_set():
                raise WebSocketError("WebSocket 未连接")
            self._send_frame(sock, 0x1, text.encode("utf-8"))

    # ---------------------------------------------------------------- 握手
    @staticmethod
    def _parse_url(url: str) -> tuple[str, str, int, str]:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in ("ws", "wss"):
            raise WebSocketError(f"不支持的协议: {url}")
        if not parts.hostname:
            raise WebSocketError(f"无效的 WebSocket 地址: {url}")
        port = parts.port or (443 if scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return scheme, parts.hostname, port, path

    def _connect(self) -> socket.socket:
        scheme, host, port, path = self._parse_url(self.url)
        sock = socket.create_connection((host, port), timeout=self.connect_timeout)
        if scheme == "wss":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = host if port in (80, 443) else f"{host}:{port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(request.encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise WebSocketError("WebSocket 握手时连接被关闭")
            buf.extend(chunk)
            if len(buf) > 65536:
                sock.close()
                raise WebSocketError("WebSocket 握手响应过大")

        header_raw, rest = bytes(buf).split(b"\r\n\r\n", 1)
        header_text = header_raw.decode("latin1")
        lines = header_text.split("\r\n")
        status_line = lines[0]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if " 101 " not in status_line:
            sock.close()
            raise WebSocketError(f"WebSocket 握手失败: {status_line}")

        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            sock.close()
            raise WebSocketError("WebSocket 握手校验失败: Sec-WebSocket-Accept 不匹配")

        sock.settimeout(0.5)
        self._initial_data = rest
        return sock

    # ---------------------------------------------------------------- 帧编码
    @staticmethod
    def _send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
        if len(payload) > 125:
            raise WebSocketError("控制帧负载过长")
        mask = os.urandom(4)
        first = 0x80 | opcode
        header = bytearray([first, 0x80 | len(payload)])
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked)

    # ---------------------------------------------------------------- 接收
    def _recv_into(self, sock: socket.socket, buf: bytearray, n: int) -> bytes:
        while len(buf) < n:
            if self._stop.is_set():
                raise _Stopped()
            try:
                ready, _, _ = select.select([sock], [], [], 0.5)
            except (OSError, ValueError):
                raise WebSocketError("连接已关闭")
            if not ready:
                self._maybe_ping(sock)
                continue
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                self._maybe_ping(sock)
                continue
            if not chunk:
                raise WebSocketError("连接被服务器关闭")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _maybe_ping(self, sock: socket.socket) -> None:
        now = time.monotonic()
        if self.ping_interval > 0 and now - self._last_ping >= self.ping_interval:
            self._last_ping = now
            try:
                self._send_frame(sock, 0x9, b"keepalive")
            except OSError:
                raise WebSocketError("发送心跳失败")

    def _read_frame(self, sock: socket.socket, buf: bytearray) -> tuple[bool, int, bytes]:
        b1, b2 = self._recv_into(sock, buf, 2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F

        if length == 126:
            length = int.from_bytes(self._recv_into(sock, buf, 2), "big")
        elif length == 127:
            length = int.from_bytes(self._recv_into(sock, buf, 8), "big")
        if length > 16 * 1024 * 1024:
            raise WebSocketError("WebSocket 帧过大")

        mask_key = self._recv_into(sock, buf, 4) if masked else None
        payload = self._recv_into(sock, buf, length) if length else b""
        if mask_key:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _read_loop(self, sock: socket.socket, initial: bytes) -> None:
        buf = bytearray(initial)
        fragments: list[bytes] = []
        fragment_opcode: int | None = None

        while not self._stop.is_set():
            fin, opcode, payload = self._read_frame(sock, buf)

            if opcode == 0x8:  # close
                try:
                    self._send_frame(sock, 0x8, payload[:125])
                except OSError:
                    pass
                raise WebSocketError("服务器关闭了 WebSocket 连接")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(sock, 0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2):
                fragments = [payload]
                fragment_opcode = opcode
            elif opcode == 0x0 and fragment_opcode is not None:
                fragments.append(payload)
            else:
                continue

            if not fin:
                continue

            data = b"".join(fragments)
            op = fragment_opcode
            fragments = []
            fragment_opcode = None
            text = data.decode("utf-8", errors="replace")
            if op != 0x1:
                continue  # 仅处理文本 JSON 消息

            try:
                message = json.loads(text)
            except json.JSONDecodeError as err:
                self._safe_call(self.on_error, WebSocketError(f"收到非法 JSON: {err}"))
                continue
            if isinstance(message, dict):
                self._safe_call(self.on_message, message)

    # ---------------------------------------------------------------- 主循环
    def _run(self) -> None:
        backoff = self.reconnect_min
        while not self._stop.is_set():
            sock: socket.socket | None = None
            was_connected = False
            try:
                sock = self._connect()
                self._sock = sock
                self._connected.set()
                self._last_ping = time.monotonic()
                was_connected = True
                backoff = self.reconnect_min
                self._safe_call(self.on_connect)
                self._read_loop(sock, self._initial_data)
            except _Stopped:
                break
            except Exception as err:  # noqa: BLE001 - 重连循环需要兜底
                if not self._stop.is_set():
                    self._safe_call(self.on_error, err)
            finally:
                self._connected.clear()
                self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if was_connected:
                    self._safe_call(self.on_disconnect)

            if self._stop.is_set() or not self.reconnect:
                break
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self.reconnect_max)

    @staticmethod
    def _safe_call(callback: Callback | None, *args: Any) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:  # noqa: BLE001
            pass

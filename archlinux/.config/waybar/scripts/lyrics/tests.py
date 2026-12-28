#!/usr/bin/env python3
"""SPlayer-Next Lyrics API Reader 自测（仅标准库 unittest）。

运行: python3 -m unittest -v tests.py
不访问真实播放器，全部使用本地 mock 与固定样例数据。
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from api_client import APIError, SPlayerAPIClient
from lyrics_parser import (
    chinese_translation,
    find_line_index,
    find_word_index,
    is_japanese_line,
    is_japanese_lyrics,
    parse_lyrics_payload,
)
from lyrics_sync import LyricsSynchronizer


SAMPLE_LYRICS = {
    "trackId": "1001",
    "lyric": [
        {
            "words": [
                {"word": "孤", "startTime": 1000, "endTime": 1200},
                {"word": "独", "startTime": 1200, "endTime": 1400},
            ],
            "translatedLyric": "lonely",
            "romanLyric": "gu du",
            "startTime": 1000,
            "endTime": 2000,
            "isBG": False,
            "isDuet": False,
            "language": "zh-CN",
        },
        {
            "words": [{"word": "第二句", "startTime": 3000, "endTime": 4000}],
            "translatedLyric": "",
            "romanLyric": "",
            "startTime": 3000,
            "endTime": 4000,
            "isBG": False,
            "isDuet": False,
            "language": "zh-CN",
        },
    ],
    "source": {"source": "online", "format": "yrc", "platform": "netease", "wordTimed": True},
    "lyricOffsetMs": 0,
}


def snapshot(track_id: str = "1001", position: int = 1500, state: str = "playing", **extra):
    data = {
        "track": {"id": track_id, "title": f"歌曲{track_id}", "duration": 20000,
                   "artists": [{"name": "测试歌手"}], "album": {"name": "测试专辑"}},
        "position": position,
        "playing": state == "playing",
        "state": state,
        "speed": 1,
        "lyricOffsetMs": 0,
        "lyricAvailable": True,
        "lyricLineCount": 2,
    }
    data.update(extra)
    return data


class ParserTests(unittest.TestCase):
    def test_parse_structure(self):
        lyrics = parse_lyrics_payload(SAMPLE_LYRICS)
        self.assertEqual(lyrics.track_id, "1001")
        self.assertEqual(len(lyrics.lines), 2)
        self.assertTrue(lyrics.word_timed)
        self.assertEqual(lyrics.format, "yrc")
        self.assertEqual(lyrics.platform, "netease")
        first = lyrics.lines[0]
        self.assertEqual(first.text, "孤独")
        self.assertEqual(first.translated, "lonely")
        self.assertEqual(first.roman, "gu du")
        self.assertEqual(len(first.words), 2)
        self.assertEqual((first.words[0].start, first.words[0].end), (1000, 1200))

    def test_parse_drops_empty_lines_and_sorts(self):
        payload = {
            "trackId": 5,
            "lyric": [
                {"words": [{"word": "later", "startTime": 5000, "endTime": 6000}], "startTime": 5000, "endTime": 6000},
                {"words": [], "startTime": 100, "endTime": 200},
                {"words": [{"word": "early", "startTime": 1000, "endTime": 2000}], "startTime": 1000, "endTime": 2000},
            ],
        }
        lyrics = parse_lyrics_payload(payload)
        self.assertEqual(lyrics.track_id, "5")
        self.assertEqual([line.text for line in lyrics.lines], ["early", "later"])
        self.assertFalse(lyrics.word_timed)
        self.assertEqual(lyrics.format, "unknown")

    def test_find_index_before_first_and_between(self):
        lyrics = parse_lyrics_payload(SAMPLE_LYRICS)
        self.assertEqual(find_line_index(lyrics.lines, 0), -1)
        self.assertEqual(find_line_index(lyrics.lines, 999), -1)
        self.assertEqual(find_line_index(lyrics.lines, 1000), 0)
        self.assertEqual(find_line_index(lyrics.lines, 2999), 0)
        self.assertEqual(find_line_index(lyrics.lines, 3000), 1)
        self.assertEqual(find_word_index(lyrics.lines[0], 0), -1)
        self.assertEqual(find_word_index(lyrics.lines[0], 1000), 0)
        self.assertEqual(find_word_index(lyrics.lines[0], 1300), 1)

    def test_japanese_detection_and_chinese_translation(self):
        payload = {
            "trackId": "j1",
            "lyric": [
                {
                    "words": [{"word": "さくら", "startTime": 1000, "endTime": 3000}],
                    "translatedLyric": "樱花",
                    "startTime": 1000,
                    "endTime": 3000,
                    "language": "ja",
                },
                {
                    "words": [{"word": "仅汉字", "startTime": 3000, "endTime": 4000}],
                    "translatedLyric": "",
                    "startTime": 3000,
                    "endTime": 4000,
                    "language": "",
                },
            ],
            "source": {"wordTimed": True},
        }
        lyrics = parse_lyrics_payload(payload)
        self.assertTrue(is_japanese_lyrics(lyrics.lines))
        self.assertTrue(is_japanese_line(lyrics.lines[0]))
        self.assertEqual(chinese_translation(lyrics.lines[0]), "樱花")
        self.assertEqual(chinese_translation(lyrics.lines[1]), "")
        self.assertFalse(is_japanese_lyrics(parse_lyrics_payload(SAMPLE_LYRICS).lines))

    def test_japanese_lyrics_show_chinese_translation_on_bar(self):
        from waybar_lyrics import build_payload

        payload = {
            "trackId": "j1",
            "lyric": [
                {
                    "words": [{"word": "さくら", "startTime": 1000, "endTime": 3000}],
                    "translatedLyric": "樱花",
                    "startTime": 1000,
                    "endTime": 3000,
                    "language": "ja",
                },
            ],
            "source": {"wordTimed": True},
        }
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(track_id="j1", position=1500, lyricLineCount=1))
        sync.apply_lyrics_payload(payload)
        view = sync.get_view(now=sync._anchor_time)
        result = build_payload(view)
        self.assertIn("樱", result["text"])
        self.assertNotIn("さくら", result["text"])

        # 非日语歌曲即使有英文翻译，栏上仍显示原文
        sync2 = LyricsSynchronizer()
        sync2.apply_now_playing(snapshot(position=1500))
        sync2.apply_lyrics_payload(SAMPLE_LYRICS)
        view2 = sync2.get_view(now=sync2._anchor_time)
        result2 = build_payload(view2)
        self.assertIn("孤", result2["text"])
        self.assertNotIn("lonely", result2["text"])


class SyncTests(unittest.TestCase):
    def test_line_match_offset_and_word(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(position=1000))
        sync.apply_lyrics_payload(SAMPLE_LYRICS)
        view = sync.get_view(now=sync._anchor_time)
        self.assertEqual(view["current_line"].text, "孤独")
        self.assertEqual(view["next_line"].text, "第二句")
        self.assertEqual(view["word_index"], 0)
        self.assertEqual(view["offset_ms"], 0)
        # 正值偏移 = 歌词提前：effective 前移
        sync.offset_ms = 500
        view = sync.get_view(now=sync._anchor_time)
        self.assertEqual(view["effective_position_ms"], 1500)
        self.assertEqual(view["word_index"], 1)

    def test_pause_freezes_position(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(position=1000))
        t0 = sync._anchor_time
        self.assertAlmostEqual(sync.get_position_ms(t0 + 1.0), 2000, delta=1)
        sync.apply_status({"state": "paused", "position": 1800})
        paused_time = sync.get_position_ms(sync._anchor_time + 5.0)
        self.assertAlmostEqual(paused_time, 1800, delta=1)

    def test_track_switch_cache_and_fetch_flag(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(track_id="1001"))
        self.assertTrue(sync.need_lyrics_fetch)
        sync.apply_lyrics_payload(SAMPLE_LYRICS)
        self.assertFalse(sync.need_lyrics_fetch)

        changed = sync.apply_now_playing(snapshot(track_id="2002", position=500))
        self.assertTrue(changed)
        self.assertEqual(sync.track_id, "2002")
        self.assertIsNone(sync.lyrics)
        self.assertTrue(sync.need_lyrics_fetch)
        self.assertEqual(sync.offset_ms, 0)

        # 切回旧歌使用缓存
        changed = sync.apply_now_playing(snapshot(track_id="1001", position=3000))
        self.assertTrue(changed)
        self.assertIsNotNone(sync.lyrics)
        self.assertEqual(sync.get_view(now=sync._anchor_time)["current_line"].text, "第二句")

    def test_stale_lyric_rejected_but_cached(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(track_id="1001", position=0))
        payload = dict(SAMPLE_LYRICS, trackId="9999")
        accepted = sync.apply_lyrics_payload(payload)
        self.assertFalse(accepted)
        self.assertIn("9999", sync.cache)
        self.assertIsNone(sync.lyrics)

    def test_ws_lyric_event_and_no_lyrics(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(track_id="1001", position=0))
        accepted = sync.apply_lyric_event({
            "source": SAMPLE_LYRICS["source"],
            "lyric": SAMPLE_LYRICS["lyric"],
        })
        self.assertTrue(accepted)
        self.assertFalse(sync.need_lyrics_fetch)

        sync.apply_now_playing(snapshot(track_id="3003", lyricAvailable=False, lyricLineCount=0))
        self.assertIsNone(sync.lyrics)
        self.assertEqual(sync.lyric_status(), "暂无歌词")

    def test_offline_freeze_and_recover(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(position=1000))
        self.assertTrue(sync.player_available)
        sync.mark_unavailable()
        self.assertFalse(sync.player_available)
        self.assertFalse(sync.playing)
        self.assertEqual(sync.state, "offline")
        self.assertEqual(sync.lyric_status(), "未连接播放器")
        frozen_time = sync._anchor_time
        self.assertAlmostEqual(sync.get_position_ms(frozen_time + 5.0), 1000, delta=1)
        # 客户端恢复后自动回到在线状态
        sync.apply_now_playing(snapshot(position=2000))
        self.assertTrue(sync.player_available)
        self.assertEqual(sync.state, "playing")
        self.assertTrue(sync.playing)

    def test_position_clamped_to_duration_and_progress(self):
        sync = LyricsSynchronizer()
        sync.apply_now_playing(snapshot(position=19000))
        self.assertEqual(sync.get_position_ms(sync._anchor_time + 10), 20000.0)


class HTTPRetryTests(unittest.TestCase):
    def test_retry_then_success_and_4xx_no_retry(self):
        calls = {"get": 0, "missing": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/status":
                    calls["get"] += 1
                    if calls["get"] < 3:
                        self.send_response(500)
                        self.end_headers()
                        self.wfile.write(b"boom")
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"state":"playing"}')
                elif self.path == "/api/missing":
                    calls["missing"] += 1
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"nope")
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api = SPlayerAPIClient(base_url=f"http://127.0.0.1:{server.server_port}", retries=3, backoff=0.01)
            self.assertEqual(api.get_status(), {"state": "playing"})
            self.assertEqual(calls["get"], 3)
            with self.assertRaises(APIError):
                api._request_json("/api/missing")
            self.assertEqual(calls["missing"], 1)
        finally:
            server.shutdown()
            server.server_close()


class MockWSServer(threading.Thread):
    """最小 RFC6455 服务器：先发 hello，服务端第一连接后主动关闭以触发重连。"""

    def __init__(self, fail_first: bool = True):
        super().__init__(daemon=True)
        self.fail_first = fail_first
        self.connections = 0
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]

    @staticmethod
    def _frame(text: str) -> bytes:
        data = text.encode()
        header = bytearray([0x81])
        if len(data) < 126:
            header.append(len(data))
        elif len(data) < 65536:
            header.append(126)
            header.extend(len(data).to_bytes(2, "big"))
        else:
            header.append(127)
            header.extend(len(data).to_bytes(8, "big"))
        return bytes(header) + data

    def run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            with conn:
                conn.settimeout(1.0)
                try:
                    req = b""
                    while b"\r\n\r\n" not in req:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        req += chunk
                    text_req = req.decode("latin1")
                    key = ""
                    for line in text_req.split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                    ).decode()
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode()
                    )
                    conn.sendall(self._frame(json.dumps({"kind": "hello", "clients": 1})))
                    if self.fail_first and self.connections == 1:
                        # 模拟服务器断线
                        time.sleep(0.1)
                        continue
                    while not self._stop.is_set():
                        time.sleep(0.05)
                        try:
                            data = conn.recv(4096)
                            if not data:
                                break
                            if data[0] & 0x0F == 0x8:
                                break
                            if data[0] & 0x0F == 0x9:
                                conn.sendall(bytes([0x8A, len(data) - 6]) + data[6:])
                        except socket.timeout:
                            continue
                except OSError:
                    pass

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


class WebSocketClientTests(unittest.TestCase):
    def test_hello_and_reconnect(self):
        from websocket_client import SPlayerWebSocketClient

        server = MockWSServer(fail_first=True)
        server.start()
        messages = []
        connects = {"n": 0}
        disconnects = {"n": 0}
        lock = threading.Lock()

        def on_message(message):
            with lock:
                messages.append(message)

        client = SPlayerWebSocketClient(
            url=f"ws://127.0.0.1:{server.port}/ws",
            on_message=on_message,
            on_connect=lambda: connects.__setitem__("n", connects["n"] + 1),
            on_disconnect=lambda: disconnects.__setitem__("n", disconnects["n"] + 1),
            reconnect=True,
            reconnect_min=0.05,
            reconnect_max=0.1,
        )
        client.start()
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline:
                with lock:
                    if connects["n"] >= 2 and len(messages) >= 2:
                        break
                time.sleep(0.02)
            self.assertEqual(connects["n"], 2)
            self.assertTrue(client.connected)
            with lock:
                self.assertEqual(messages[0].get("kind"), "hello")
                self.assertEqual(messages[1].get("kind"), "hello")
            # 主动发送一帧，服务器回 pong/无报错即可
            client.send_json({"op": "pause"})
            time.sleep(0.1)
            self.assertEqual(disconnects["n"], 1)
        finally:
            client.stop()
            server.stop()


if __name__ == "__main__":
    unittest.main()

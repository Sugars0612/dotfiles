#!/usr/bin/env python3
"""SPlayer-Next Lyrics API Reader —— 终端独立测试程序。

用法:
    python main.py [--url http://127.0.0.1:14558] [--ws-url ws://127.0.0.1:14558/ws]
                   [--poll 1.0] [--no-ws] [--once]

数据来源仅为 SPlayer-Next 官方 HTTP API + WebSocket API，不使用 MPRIS/playerctl。
"""

from __future__ import annotations

import argparse
import json
import queue
import shutil
import sys
import time
from typing import Any

from api_client import APIError, SPlayerAPIClient
from lyrics_parser import Lyrics
from lyrics_sync import LyricsSynchronizer
from websocket_client import SPlayerWebSocketClient, WebSocketError

DEFAULT_URL = "http://127.0.0.1:14558"
DEFAULT_WS_URL = "ws://127.0.0.1:14558/ws"

RESET = "\033[0m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"
BOLD = "\033[1m"
BOLD_CYAN = "\033[1;36m"
CLEAR = "\033[H\033[J"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"


def format_time(ms: float | int | None) -> str:
    if not isinstance(ms, (int, float)) or ms < 0:
        return "--:--"
    total_seconds = int(ms // 1000)
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def progress_bar(position_ms: float, duration_ms: int, width: int = 30) -> str:
    if duration_ms <= 0:
        return "[" + "?" * width + "]"
    ratio = max(0.0, min(1.0, position_ms / duration_ms))
    filled = int(round(ratio * width))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _render_lyric_line(view: dict[str, Any], *, color: bool) -> str:
    line = view.get("current_line")
    if line is None:
        return ""
    lyrics: Lyrics | None = view.get("lyrics")
    word_index = view.get("word_index", -1)
    if (
        color
        and lyrics is not None
        and lyrics.word_timed
        and word_index is not None
        and word_index >= 0
        and line.words
    ):
        parts: list[str] = []
        for index, word in enumerate(line.words):
            if index == word_index:
                parts.append(f"{BOLD_CYAN}{word.text}{RESET}")
            else:
                parts.append(word.text)
        return "".join(parts)
    return line.text


def _status_label(state: str, playing: bool) -> str:
    if playing:
        return f"▶ 播放中 ({state})"
    mapping = {
        "paused": "⏸ 已暂停",
        "stopped": "⏹ 已停止",
        "loading": "⏳ 加载中",
        "idle": "⏸ 空闲",
    }
    return mapping.get(state, f"⏸ {state}")


def render_screen(view: dict[str, Any], info: dict[str, Any], color: bool) -> str:
    lines: list[str] = []
    if color:
        lines.append(CLEAR + HIDE_CURSOR)

    offline = not view.get("player_available", True) or view.get("state") == "offline"
    if offline:
        lines.append("♪ SPlayer-Next 未运行 / 等待连接")
        lines.append("状态: ⏹ 未连接（启动 SPlayer-Next 后自动恢复）")
        if info.get("http_error"):
            lines.append(f"HTTP 错误: {info['http_error']}")
        if info.get("ws_message"):
            lines.append(f"提示: {info['ws_message']}")
        lines.append("─" * 60)
        lines.append("请确认 SPlayer-Next 已启动，并在 设置 → 外部 API 中开启 API")
        lines.append("")
        lines.append("Ctrl+C 退出")
        return "\n".join(lines)

    title = view.get("title") or "（无歌曲）"
    artists = ", ".join(view.get("artists") or []) or "未知歌手"
    lines.append(f"♪ {title}")
    lines.append(f"歌手: {artists}")

    state = view.get("state") or "idle"
    playing = bool(view.get("playing"))
    lines.append(f"状态: {_status_label(state, playing)}")

    position = view.get("position_ms", 0.0)
    duration = view.get("duration_ms", 0) or 0
    lines.append(
        f"进度: {format_time(position)} / {format_time(duration)} "
        f"{progress_bar(position, duration)}"
    )
    lines.append(
        f"歌词: {view.get('lyric_status', '')}  |  "
        f"WS: {'已连接' if info.get('ws_connected') else '未连接'}  |  "
        f"HTTP: {'正常' if info.get('http_ok') else '失败'}"
    )

    if info.get("ws_message"):
        lines.append(f"{DIM}提示: {info['ws_message']}{RESET}" if color else f"提示: {info['ws_message']}")
    if info.get("http_error"):
        lines.append(f"HTTP 错误: {info['http_error']}")

    lines.append("─" * 60)

    lyrics: Lyrics | None = view.get("lyrics")
    current = view.get("current_line")
    next_line = view.get("next_line")

    if current is not None:
        text = _render_lyric_line(view, color=color)
        lines.append(f"当前: {text}")
        if lyrics is not None and lyrics.source_format:
            extra = lyrics.source_format.upper()
            if lyrics.word_timed:
                extra += " 逐字"
            if lyrics.platform:
                extra += f" / {lyrics.platform}"
            lines.append(f"{DIM}来源: {extra}{RESET}" if color else f"来源: {extra}")
        if current.translated:
            lines.append(f"翻译: {current.translated}")
        if current.roman:
            lines.append(f"音译: {current.roman}")
    elif view.get("has_lyrics"):
        lines.append("当前: （前奏 / 等待歌词）")
    else:
        lines.append(f"当前: {view.get('lyric_status', '暂无歌词')}")

    if next_line is not None:
        lines.append(f"下一句: {next_line.text}")
        if next_line.translated:
            lines.append(f"下一句翻译: {next_line.translated}")

    if view.get("current_index", -1) >= 0 and lyrics is not None:
        lines.append(f"{DIM}行 {view['current_index'] + 1}/{len(lyrics.lines)}{RESET}" if color else f"行 {view['current_index'] + 1}/{len(lyrics.lines)}")

    lines.append("")
    lines.append("Ctrl+C 退出")
    return "\n".join(lines)


def print_once(view: dict[str, Any]) -> None:
    title = view.get("title") or "（无歌曲）"
    artists = ", ".join(view.get("artists") or []) or "未知歌手"
    print(f"歌曲: {title}")
    print(f"歌手: {artists}")
    print(f"播放状态: {view.get('state')} (playing={view.get('playing')})")
    print(
        f"进度: {format_time(view.get('position_ms'))} / "
        f"{format_time(view.get('duration_ms'))}"
    )
    print(f"歌词状态: {view.get('lyric_status')}")
    current = view.get("current_line")
    next_line = view.get("next_line")
    print(f"当前歌词: {current.text if current else '（无）'}")
    if current is not None:
        if current.translated:
            print(f"翻译: {current.translated}")
        if current.roman:
            print(f"音译: {current.roman}")
    print(f"下一句: {next_line.text if next_line else '（无）'}")
    if next_line is not None and next_line.translated:
        print(f"下一句翻译: {next_line.translated}")
    lyrics: Lyrics | None = view.get("lyrics")
    if lyrics is not None:
        print(
            f"歌词格式: {lyrics.source_format or 'unknown'} "
            f"逐字={lyrics.word_timed} 平台={lyrics.platform or '-'} "
            f"行数={len(lyrics.lines)}"
        )


def fetch_once(
    api: SPlayerAPIClient,
    sync: LyricsSynchronizer,
    *,
    fetch_lyrics: bool = True,
    attempts: int | None = None,
) -> tuple[bool, str | None]:
    """拉取一次 now-playing（失败时退回 status），并按需拉取歌词。"""
    try:
        snapshot = api.get_now_playing(attempts=attempts)
        sync.apply_now_playing(snapshot)
    except APIError as err:
        # now-playing 失败时尝试 status，至少能显示播放状态/进度
        message = str(err)
        try:
            status = api.get_status(attempts=attempts)
            sync.apply_status(status)
            return True, f"now-playing 失败，已用 status: {message}"
        except APIError:
            return False, message

    if fetch_lyrics and sync.track_id:
        if sync.need_lyrics_fetch or (
            sync.lyrics is None and sync.lyric_available is not False
        ):
            try:
                payload = api.get_lyrics(attempts=attempts)
                sync.apply_lyrics_payload(payload)
            except APIError as err:
                sync.need_lyrics_fetch = True
                return True, f"歌词拉取失败: {err}"
    return True, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SPlayer-Next Lyrics API Reader（终端实时歌词）"
    )
    parser.add_argument("--url", default=DEFAULT_URL, help=f"HTTP API 地址（默认 {DEFAULT_URL}）")
    parser.add_argument("--ws-url", default=DEFAULT_WS_URL, help=f"WebSocket 地址（默认 {DEFAULT_WS_URL}）")
    parser.add_argument("--poll", type=float, default=1.0, help="HTTP 轮询间隔秒（默认 1.0）")
    parser.add_argument("--no-ws", action="store_true", help="禁用 WebSocket，仅 HTTP 轮询")
    parser.add_argument("--once", action="store_true", help="只输出一次当前状态并退出")
    parser.add_argument("--no-color", action="store_true", help="禁用 ANSI 颜色/清屏")
    parser.add_argument("--check-ws", action="store_true", help="只探测 WebSocket 连接是否可用")
    args = parser.parse_args(argv)

    api = SPlayerAPIClient(base_url=args.url)
    sync = LyricsSynchronizer()

    if args.check_ws:
        result: dict[str, Any] = {"connected": False}

        def _on_message(message: dict[str, Any]) -> None:
            result["last_message"] = message
            if message.get("kind") == "hello":
                result["hello"] = message
                probe_stop.set()

        probe_stop = __import__("threading").Event()
        client = SPlayerWebSocketClient(
            url=args.ws_url,
            on_message=_on_message,
            on_connect=lambda: result.__setitem__("connected", True),
            on_error=lambda err: result.setdefault("error", str(err)),
            reconnect=False,
            connect_timeout=3.0,
        )
        client.start()
        probe_stop.wait(5.0)
        client.stop()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if "hello" in result else 1

    if args.once:
        ok, message = fetch_once(api, sync)
        if message:
            print(message, file=sys.stderr)
        if not ok:
            return 1
        print_once(sync.get_view())
        return 0

    # 交互/实时模式
    message_queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()
    ws_info: dict[str, Any] = {"connected": False, "last_error": None}

    def on_ws_message(message: dict[str, Any]) -> None:
        message_queue.put(("message", message))

    def on_ws_connect() -> None:
        message_queue.put(("connected", None))

    def on_ws_disconnect() -> None:
        message_queue.put(("disconnected", None))

    def on_ws_error(error: Exception) -> None:
        message_queue.put(("error", str(error)))

    ws_client: SPlayerWebSocketClient | None = None
    if not args.no_ws:
        ws_client = SPlayerWebSocketClient(
            url=args.ws_url,
            on_message=on_ws_message,
            on_connect=on_ws_connect,
            on_disconnect=on_ws_disconnect,
            on_error=on_ws_error,
        )
        ws_client.start()

    interactive = sys.stdout.isatty()
    color = interactive and not args.no_color

    info: dict[str, Any] = {
        "ws_connected": False,
        "ws_message": None,
        "http_ok": False,
        "http_error": None,
    }

    next_poll = 0.0
    next_lyric_retry = 0.0
    last_render = 0.0
    poll_interval = max(0.1, args.poll)
    render_interval = 0.1

    def handle_ws_message(message: dict[str, Any]) -> None:
        nonlocal next_poll
        kind = message.get("kind")
        if kind == "hello":
            return
        if kind != "event":
            return
        event_type = message.get("type")
        data = message.get("data")
        if event_type == "status":
            sync.apply_status(data)
            next_poll = 0.0
        elif event_type == "track":
            sync.apply_track_event(data)
            next_poll = 0.0
        elif event_type == "lyric":
            sync.apply_lyric_event(data)
        elif event_type == "lyricOffset":
            sync.apply_lyric_offset_event(data)
        elif event_type in ("ended", "transition"):
            next_poll = 0.0

    try:
        while True:
            now = time.monotonic()

            # 处理 WS 队列
            while True:
                try:
                    kind, value = message_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "message":
                    handle_ws_message(value)
                elif kind == "connected":
                    info["ws_connected"] = True
                    info["ws_message"] = None
                    sync.mark_lyrics_stale()
                    next_poll = 0.0
                elif kind == "disconnected":
                    info["ws_connected"] = False
                elif kind == "error":
                    info["ws_message"] = f"WebSocket 不可用/重连中: {value}"
                    if "403" in value:
                        info["ws_message"] = (
                            "WebSocket 被拒绝（403）: 请确认 SPlayer-Next 设置 → 外部 API 已开启 "
                            "WebSocket；当前继续使用 HTTP 轮询"
                        )
                    info["ws_connected"] = False

            # HTTP 轮询
            if now >= next_poll:
                ok, message = fetch_once(
                    api,
                    sync,
                    fetch_lyrics=(now >= next_lyric_retry),
                    attempts=1,
                )
                info["http_ok"] = ok
                info["http_error"] = None if ok else message
                if ok and message and "歌词拉取失败" in message:
                    info["http_error"] = message
                    next_lyric_retry = now + 2.0
                if not ok:
                    sync.mark_unavailable()
                next_poll = now + poll_interval

            # 渲染
            if interactive:
                if now - last_render >= render_interval:
                    view = sync.get_view()
                    screen = render_screen(view, info, color)
                    sys.stdout.write(screen + "\n")
                    sys.stdout.flush()
                    last_render = now
            else:
                # 非 TTY：有变化时按行输出，避免大量清屏转义
                if now - last_render >= max(render_interval, 0.25):
                    view = sync.get_view()
                    if not view.get("player_available", True):
                        print("[--:--] SPlayer-Next 未运行 / 等待连接", flush=True)
                    else:
                        current = view.get("current_line")
                        line_text = current.text if current else view.get("lyric_status", "")
                        print(
                            f"[{format_time(view.get('position_ms'))}] "
                            f"{view.get('title', '')} - {view.get('state')} | {line_text}",
                            flush=True,
                        )
                    last_render = now

            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        if ws_client is not None:
            ws_client.stop()
        if color:
            sys.stdout.write(SHOW_CURSOR + RESET + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Waybar 自定义模块：平时显示当前歌词（逐字高亮/跳字），悬停显示歌曲信息。

播放/暂停按钮已拆成独立模块（--icon-only），避免歌词滚动时挤压图标间距。

- 数据来自 SPlayer-Next 外部 API（HTTP 轮询 + WebSocket 事件）
- 输出 Waybar custom module 的 JSON：{"text": ..., "tooltip": ..., "class": ...}
- 文本使用 Pango markup：当前字/词高亮，已唱部分变暗，长句自动跟随当前词滚动
- 鼠标悬停时 Waybar 显示 tooltip：歌名、歌手、专辑、状态、进度、当前/下一句、
  翻译与歌词加载状态
"""

from __future__ import annotations

import argparse
import html
import json
import os
import queue
import signal
import sys
import time
import unicodedata
from pathlib import Path

# 允许直接以脚本路径运行（waybar exec）时导入同目录模块
sys.path.insert(0, str(Path(__file__).resolve().parent))

from api_client import DEFAULT_BASE_URL, SPlayerAPIClient  # noqa: E402
from lyrics_parser import (  # noqa: E402
    LyricLine,
    Word,
    chinese_translation,
    is_japanese_line,
    is_japanese_lyrics,
)
from lyrics_sync import LyricsSynchronizer  # noqa: E402
from main import DEFAULT_WS_URL, fetch_once  # noqa: E402
from websocket_client import SPlayerWebSocketClient  # noqa: E402

# ==================== 用户配置区（改完重载 Waybar 生效：pkill -USR2 waybar） ====================

# 歌词显示区宽度（单位 em；中文 1 字 ≈ 1em，英文约 0.6em/字符）。
# 例如 8.0 约等于 8 个中文字/词；超出会自动滚动。
# 修改后请同步把 ~/.config/waybar/style.css 中 #custom-mpris 的 min-width
# 改成 WINDOW_EM（当前 8.0 → 8em），否则栏宽可能不匹配。
WINDOW_EM = 8.0

# 当前正在唱的字/词的颜色（Pango 颜色名或 #RRGGBB）
ACCENT = "#cba6f7"

# 已唱部分的颜色
DIM = "#6c7086"

# 栏上播放控制按钮图标（独立模块 --icon-only，点击切换播放/暂停）
PLAY_ICON = "▶"      # 暂停/停止时显示，点击播放
PAUSE_ICON = "⏸"     # 播放中显示，点击暂停

# 图标与歌词的固定间距在 ~/.config/waybar/style.css 中通过两个模块的
# padding / margin 控制（#custom-mpris-icon 与 #custom-mpris）。

# 中文字符/拉丁字符的宽度估算（em）；换字体后可微调
CJK_EM = 1.0
LATIN_EM = 0.6

# SPlayer-Next API / WebSocket 地址（默认端口 14558）
API_URL = DEFAULT_BASE_URL
WS_URL = DEFAULT_WS_URL

# 歌词模块进程会把播放/暂停状态写到这个文件，供图标模块用 tail -F 读取，
# 避免两个 Waybar 模块各自启动 Python 进程重复轮询/连接 WebSocket。
ICON_STATE_PATH = Path.home() / ".cache" / "waybar-lyrics" / "icon.json"

# 是否启用 WebSocket（关掉后只靠 HTTP 轮询）
USE_WEBSOCKET = True

# HTTP 轮询间隔（秒），越小越及时，但请求越频繁
POLL_INTERVAL = 0.8

# 渲染/检查间隔（秒），越小越跟手，CPU 占用略高
TICK_INTERVAL = 0.06

# HTTP 请求超时（秒）与失败重试次数
HTTP_TIMEOUT = 1.0
HTTP_RETRIES = 1

# 歌词拉取失败后的重试等待（秒）
LYRIC_RETRY_DELAY = 2.0

# 点击播放/暂停按钮时等待 WebSocket 连接的超时（秒）
CONTROL_TIMEOUT = 2.0

# ==================== 配置区结束 ====================


def _char_em(ch: str) -> float:
    """估算单个字符宽度（em）。中文/全角按 1em，拉丁字符按 0.6em。"""
    if unicodedata.combining(ch):
        return 0.0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return CJK_EM
    return LATIN_EM


def _text_em(text: str) -> float:
    return sum(_char_em(ch) for ch in text or "")


def _fit_em(text: str, limit: float) -> str:
    """按 em 宽度截断文本，保证不超过 limit（用于回退歌名等非歌词文本）。"""
    text = text or ""
    if _text_em(text) <= limit:
        return text
    out: list[str] = []
    used = 0.0
    ellipsis = _char_em("…")
    for ch in text:
        w = _char_em(ch)
        if used + w + ellipsis > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _slot(text: str) -> str:
    """生成不超过 WINDOW_EM 宽度的文本（用于回退歌名/无歌词等状态，左对齐）。"""
    return _fit_em(text, WINDOW_EM)


def _slot_markup(text: str) -> str:
    """回退文本（自动截断）；固定宽度由 CSS 的 min-width 保证。"""
    return _esc(_fit_em(text, WINDOW_EM))


def _write_json_atomic(path: Path, payload: dict) -> None:
    """原子写入图标状态文件，供 Waybar 图标模块读取。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _fmt_time(ms: float) -> str:
    if ms is None:
        return "--:--"
    total = max(0, int(float(ms) // 1000))
    minutes, seconds = divmod(total, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _expand_units(words, limit: float, line=None) -> list[tuple[str, int, int, int]]:
    """把超宽单词（通常是行级 LRC 的整行）拆成按时间线性分布的字符单元。"""
    units: list[tuple[str, int, int, int]] = []
    for wi, word in enumerate(words):
        text = word.text or ""
        if _text_em(text) <= limit:
            units.append((text, word.start, word.end, wi))
            continue
        chars = list(text)
        count = len(chars)
        start_t, end_t = word.start, word.end
        if end_t <= start_t and line is not None:
            start_t, end_t = line.start, line.end
        duration = max(0, end_t - start_t)
        for ci, ch in enumerate(chars):
            s = start_t + (duration * ci) // max(1, count)
            e = start_t + (duration * (ci + 1)) // max(1, count)
            units.append((ch, s, e, wi))
    return units


def _translation_line(line: LyricLine) -> LyricLine:
    """把中文翻译按原行起止时间线性切成字符，复用逐字高亮/滚动渲染。"""
    text = chinese_translation(line)
    if not text:
        return line

    chars = list(text)
    count = len(chars)
    start = line.start
    end = line.end
    if end <= start:
        end = start + max(1000, count * 100)
    duration = end - start

    words: list[Word] = []
    for i, ch in enumerate(chars):
        word_start = start + (duration * i) // max(1, count)
        word_end = start + (duration * (i + 1)) // max(1, count)
        words.append(Word(text=ch, start=word_start, end=max(word_end, word_start)))

    return LyricLine(
        start=start,
        end=end,
        words=words,
        translated=line.translated,
        roman=line.roman,
        is_bg=line.is_bg,
        is_duet=line.is_duet,
        language=line.language,
    )


def render_line(line, word_index: int, window: float | None = None, position_ms: float | None = None) -> str:
    """渲染当前行：固定 WINDOW_EM 宽度窗口，当前词/字居中，超出时随进度滚动。"""
    if line is None:
        return ""
    words = list(line.words or [])
    limit = WINDOW_EM if window is None else float(window)

    if not words:
        raw = _fit_em(line.text, limit)
        return _esc(raw)

    units = _expand_units(words, limit, line)
    n = len(units)

    if position_ms is not None:
        cur = -1
        for i, (_, start_t, _, _) in enumerate(units):
            if start_t <= position_ms:
                cur = i
            else:
                break
    else:
        cur = -1
        if 0 <= word_index < len(words):
            for i, (_, _, _, wi) in enumerate(units):
                if wi == word_index:
                    cur = i
                    break

    widths = [_text_em(unit[0]) for unit in units]

    if cur < 0:
        start, end, used = 0, 0, 0.0
        while end < n and used + widths[end] <= limit:
            used += widths[end]
            end += 1
        if end == 0 and n > 0:
            end = 1
    elif widths[cur] > limit:
        start, end, used = cur, cur + 1, limit
    else:
        start = right = cur
        used = widths[cur]
        left_w = right_w = 0.0
        while True:
            can_left = start > 0 and used + widths[start - 1] <= limit
            can_right = right < n - 1 and used + widths[right + 1] <= limit
            if not can_left and not can_right:
                break
            if can_left and (not can_right or left_w <= right_w):
                start -= 1
                w = widths[start]
                used += w
                left_w += w
            else:
                right += 1
                w = widths[right]
                used += w
                right_w += w
        end = right + 1

    parts: list[str] = []
    for i in range(start, end):
        raw = units[i][0]
        if _text_em(raw) > limit:
            raw = _fit_em(raw, limit)
        text = _esc(raw)
        if i == cur:
            parts.append(f'<span foreground="{ACCENT}" weight="bold">{text}</span>')
        elif cur >= 0 and i < cur:
            parts.append(f'<span foreground="{DIM}">{text}</span>')
        else:
            parts.append(text)

    return "".join(parts)


def _state_label(view: dict) -> str:
    state = view.get("state") or "idle"
    if not view.get("player_available", True):
        return "⏹ 未连接"
    if state == "playing":
        return "▶ 播放中"
    if state == "paused":
        return "⏸ 已暂停"
    if state == "stopped":
        return "⏹ 已停止"
    return state


def build_icon_payload(view: dict) -> dict:
    """独立播放/暂停按钮模块的输出。"""
    available = view.get("player_available", True)
    state = view.get("state") or "idle"
    playing = bool(view.get("playing")) or state == "playing"
    icon = PAUSE_ICON if playing else PLAY_ICON
    if not available:
        css_class = "offline"
        tooltip = "SPlayer-Next 未运行"
    else:
        css_class = "paused" if state == "paused" else ("playing" if state == "playing" else "idle")
        tooltip = "点击暂停" if playing else "点击播放"
    return {"text": icon, "tooltip": _esc(tooltip), "class": css_class}


def build_payload(view: dict) -> dict:
    title = (view.get("title") or "").strip()
    artists = [a for a in (view.get("artists") or []) if a]
    artist = " / ".join(artists)
    album = (view.get("album") or "").strip()
    available = view.get("player_available", True)
    state = view.get("state") or "idle"
    current = view.get("current_line")
    next_line = view.get("next_line")
    position = view.get("position_ms") or 0
    effective_position = view.get("effective_position_ms")
    duration = view.get("duration_ms") or 0
    word_index = view.get("word_index", -1)

    # ---------------- 栏上文字
    if not available:
        text = _slot_markup('未连接')
        css_class = "offline"
        tooltip = (
            "SPlayer-Next 未运行或外部 API 不可用\n"
            "请启动 SPlayer-Next 并确认设置 → 外部 API 已开启\n"
            "启动后会自动恢复"
        )
        return {"text": text, "tooltip": _esc(tooltip), "class": css_class}

    if not view.get("track_id"):
        text = _slot_markup('无歌曲')
        css_class = "idle"
        tooltip = "当前没有正在播放的歌曲"
        return {"text": text, "tooltip": _esc(tooltip), "class": css_class}

    if current is not None:
        lyrics = view.get("lyrics")
        japanese = (
            (lyrics is not None and is_japanese_lyrics(lyrics.lines))
            or is_japanese_line(current)
        )
        display_line = _translation_line(current) if japanese else current
        line_markup = render_line(display_line, word_index, position_ms=effective_position)
        text = line_markup
    else:
        # 没有当前歌词（歌曲本身无歌词，或处于前奏/间奏/加载中）：显示歌曲名 - 作者
        fallback = " - ".join(x for x in (title, artist) if x) or "未知歌曲"
        text = _slot_markup(fallback)

    if state == "paused":
        css_class = "paused"
    elif state == "playing":
        css_class = "playing"
    else:
        css_class = "idle"

    # ---------------- 悬停提示：详细歌曲信息
    lines: list[str] = []
    if title or artist:
        lines.append(f"{title or '未知歌曲'}" + (f" - {artist}" if artist else ""))
    if album:
        lines.append(f"专辑: {album}")
    lines.append(f"状态: {_state_label(view)}    进度: {_fmt_time(position)} / {_fmt_time(duration)}")
    if current is not None:
        lines.append(f"歌词: {current.text}")
        if getattr(current, "translated", ""):
            lines.append(f"翻译: {current.translated}")
        if getattr(current, "roman", ""):
            lines.append(f"音译: {current.roman}")
    else:
        lines.append(f"歌词: （无）")
    if next_line is not None:
        lines.append(f"下一句: {next_line.text}")
    status = view.get("lyric_status")
    if status:
        lines.append(f"歌词状态: {status}")
    tooltip = "\n".join(lines)

    return {"text": text, "tooltip": _esc(tooltip), "class": css_class}


def toggle_playback(url: str = API_URL, ws_url: str = WS_URL) -> int:
    """点击按钮：按当前状态发送 WebSocket 的 {"op":"pause"} 或 {"op":"play"}。"""
    api = SPlayerAPIClient(base_url=url, timeout=HTTP_TIMEOUT, retries=1)
    try:
        snapshot = api.get_now_playing(attempts=1)
    except Exception:
        return 1

    playing = bool(snapshot.get("playing")) or snapshot.get("state") == "playing"
    op = "pause" if playing else "play"

    ws = SPlayerWebSocketClient(
        url=ws_url,
        reconnect=False,
        connect_timeout=CONTROL_TIMEOUT,
    )
    ws.start()
    try:
        deadline = time.monotonic() + CONTROL_TIMEOUT
        while not ws.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        if not ws.connected:
            return 1
        ws.send_json({"op": op})
        time.sleep(0.05)
        return 0
    except Exception:
        return 1
    finally:
        ws.stop(timeout=0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Waybar SPlayer-Next 歌词模块")
    parser.add_argument("--url", default=API_URL, help="HTTP API 地址")
    parser.add_argument("--ws-url", default=WS_URL, help="WebSocket 地址")
    parser.add_argument("--poll", type=float, default=POLL_INTERVAL, help="HTTP 轮询间隔秒")
    parser.add_argument("--interval", type=float, default=TICK_INTERVAL, help="渲染/输出检查间隔秒")
    parser.add_argument("--no-ws", action="store_true", help="禁用 WebSocket")
    parser.add_argument("--once", action="store_true", help="只输出一次 JSON 并退出")
    parser.add_argument("--toggle", action="store_true", help="切换播放/暂停并退出（供 Waybar 点击调用）")
    parser.add_argument("--icon-only", action="store_true", help="只输出播放/暂停按钮图标（独立模块）")
    args = parser.parse_args(argv)

    if args.toggle:
        return toggle_playback(args.url, args.ws_url)

    payload_builder = build_icon_payload if args.icon_only else build_payload
    api = SPlayerAPIClient(base_url=args.url, timeout=HTTP_TIMEOUT, retries=HTTP_RETRIES)
    sync = LyricsSynchronizer()

    if args.once:
        ok, message = fetch_once(api, sync, attempts=1)
        if not ok:
            sync.mark_unavailable()
        print(json.dumps(payload_builder(sync.get_view()), ensure_ascii=False), flush=True)
        return 0 if ok else 1

    stop = {"flag": False}

    def _handle_signal(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    message_queue: "queue.Queue[tuple[str, object]]" = queue.Queue()

    def on_ws_message(message):
        message_queue.put(("message", message))

    def on_ws_connect():
        message_queue.put(("connected", None))

    def on_ws_disconnect():
        message_queue.put(("disconnected", None))

    def on_ws_error(error):
        message_queue.put(("error", str(error)))

    ws_client = None
    if USE_WEBSOCKET and not args.no_ws:
        ws_client = SPlayerWebSocketClient(
            url=args.ws_url,
            on_message=on_ws_message,
            on_connect=on_ws_connect,
            on_disconnect=on_ws_disconnect,
            on_error=on_ws_error,
        )
        ws_client.start()

    next_poll = 0.0
    next_lyric_retry = 0.0
    last_key = ""
    last_icon_key = ""
    poll_interval = max(0.1, args.poll)
    tick = max(0.02, args.interval)

    def handle_ws_message(message: dict) -> None:
        nonlocal next_poll
        if not isinstance(message, dict):
            return
        if message.get("kind") != "event":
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
        while not stop["flag"]:
            now = time.monotonic()

            while True:
                try:
                    kind, value = message_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "message":
                    handle_ws_message(value)  # type: ignore[arg-type]
                elif kind == "connected":
                    sync.mark_lyrics_stale()
                    next_poll = 0.0
                # disconnected/error：继续 HTTP 轮询即可，WS 会自动重连

            if now >= next_poll:
                ok, message = fetch_once(
                    api,
                    sync,
                    fetch_lyrics=(now >= next_lyric_retry),
                    attempts=1,
                )
                if not ok:
                    sync.mark_unavailable()
                elif message and "歌词拉取失败" in message:
                    next_lyric_retry = now + LYRIC_RETRY_DELAY
                next_poll = now + poll_interval

            view = sync.get_view()
            payload = payload_builder(view)
            key = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            if key != last_key:
                print(json.dumps(payload, ensure_ascii=False), flush=True)
                last_key = key

            # 仅歌词主进程负责写图标状态（--icon-only 独立运行时跳过）。
            if not args.icon_only:
                icon_payload = build_icon_payload(view)
                icon_key = json.dumps(icon_payload, ensure_ascii=False, sort_keys=True)
                if icon_key != last_icon_key or not ICON_STATE_PATH.exists():
                    _write_json_atomic(ICON_STATE_PATH, icon_payload)
                    last_icon_key = icon_key

            time.sleep(tick)
    except KeyboardInterrupt:
        pass
    finally:
        if ws_client is not None:
            ws_client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

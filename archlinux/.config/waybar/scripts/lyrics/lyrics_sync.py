"""歌词解析结果与播放状态的同步逻辑。

关键真实语义（来自 SPlayer-Next 源码）：
- 当前行 = startTime <= position + lyricOffsetMs 的最后一行
- lyricOffsetMs 正值为歌词提前（effective_position = position + offset）
- 播放中位置按 speed 本地外推；暂停/停止时冻结
- 歌词缓存按 trackId 保存，切歌后自动使用缓存并标记需要重新拉取
"""

from __future__ import annotations

import time
from typing import Any

from lyrics_parser import (
    Lyrics,
    find_line_index,
    find_word_index,
    parse_lyrics_payload,
)

LYRIC_OFFSET_LIMIT_MS = 60_000


class LyricsSynchronizer:
    def __init__(self) -> None:
        self.track: dict[str, Any] | None = None
        self.track_id: str | None = None
        self.track_version = 0

        self.lyrics: Lyrics | None = None
        self.cache: dict[str, Lyrics] = {}

        self.offset_ms: int = 0
        self.state: str = "idle"
        self.playing: bool = False
        self.speed: float = 1.0
        self.duration_ms: int = 0
        self.player_available: bool = True

        self.lyric_available: bool | None = None
        self.lyric_line_count: int | None = None
        self.need_lyrics_fetch: bool = False

        self._anchor_pos: float = 0.0
        self._anchor_time: float = time.monotonic()

    # ------------------------------------------------------------ 状态更新
    def _set_track(self, track: Any) -> bool:
        """设置/更新当前歌曲，返回是否发生切歌。"""
        if not isinstance(track, dict) or track.get("id") is None:
            new_track: dict[str, Any] | None = None
            new_id: str | None = None
        else:
            new_track = track
            new_id = str(track["id"])

        changed = new_id != self.track_id
        self.track = new_track
        if not changed:
            duration = new_track.get("duration") if new_track else None
            if isinstance(duration, (int, float)) and duration > 0:
                self.duration_ms = int(duration)
            return False

        self.track_id = new_id
        self.track_version += 1
        self.offset_ms = 0
        self.lyric_available = None
        self.lyric_line_count = None
        self.need_lyrics_fetch = False
        self._anchor_pos = 0.0
        self._anchor_time = time.monotonic()

        if new_track:
            duration = new_track.get("duration")
            if isinstance(duration, (int, float)) and duration > 0:
                self.duration_ms = int(duration)
            else:
                self.duration_ms = 0
        else:
            self.duration_ms = 0

        # 切换歌曲时先使用缓存
        self.lyrics = self.cache.get(new_id) if new_id else None
        return True

    def _set_position(self, position_ms: Any) -> None:
        if isinstance(position_ms, (int, float)) and not isinstance(position_ms, bool):
            self._anchor_pos = max(0.0, float(position_ms))
            self._anchor_time = time.monotonic()

    def apply_now_playing(self, snapshot: Any) -> bool:
        """应用 GET /api/now-playing 的快照，返回是否切歌。"""
        if not isinstance(snapshot, dict):
            return False

        self.player_available = True
        changed = self._set_track(snapshot.get("track"))

        state = snapshot.get("state")
        if isinstance(state, str):
            self.state = state
        playing = snapshot.get("playing")
        if isinstance(playing, bool):
            self.playing = playing
        else:
            self.playing = self.state == "playing"

        speed = snapshot.get("speed")
        if isinstance(speed, (int, float)) and speed > 0:
            self.speed = float(speed)

        offset = snapshot.get("lyricOffsetMs")
        if isinstance(offset, (int, float)) and not isinstance(offset, bool):
            self.offset_ms = max(
                -LYRIC_OFFSET_LIMIT_MS,
                min(LYRIC_OFFSET_LIMIT_MS, int(offset)),
            )

        self._set_position(snapshot.get("position"))

        available = snapshot.get("lyricAvailable")
        line_count = snapshot.get("lyricLineCount")
        if isinstance(available, bool):
            self.lyric_available = available
        if isinstance(line_count, int) and not isinstance(line_count, bool):
            self.lyric_line_count = line_count

        if not self.track_id:
            self.lyrics = None
            self.need_lyrics_fetch = False
        elif self.lyric_available is False:
            # 当前明确无歌词
            self.lyrics = None
            self.cache.pop(self.track_id, None)
            self.need_lyrics_fetch = False
        elif self.lyric_available is True:
            if self.lyrics is None:
                self.need_lyrics_fetch = True
            elif (
                self.lyric_line_count is not None
                and len(self.lyrics.lines) != self.lyric_line_count
            ):
                self.need_lyrics_fetch = True

        return changed

    def apply_status(self, data: Any) -> None:
        """应用 /api/status 或 WS status 事件 data。"""
        if not isinstance(data, dict):
            return
        self.player_available = True
        state = data.get("state")
        if isinstance(state, str):
            self.state = state
        self.playing = self.state == "playing"

        speed = data.get("speed")
        if isinstance(speed, (int, float)) and speed > 0:
            self.speed = float(speed)

        duration = data.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            self.duration_ms = int(duration)

        if "position" in data:
            self._set_position(data.get("position"))

    def apply_track_event(self, data: Any) -> bool:
        """应用 WS track 事件（data 为事件 data 字段）。"""
        track = data.get("track") if isinstance(data, dict) else None
        return self._set_track(track)

    def apply_lyric_event(self, data: Any) -> bool:
        """应用 WS lyric 事件 data（{source, lyric} 或完整快照）。"""
        if not isinstance(data, dict):
            return False

        payload = dict(data)
        if "trackId" not in payload:
            payload["trackId"] = self.track_id
        parsed = parse_lyrics_payload(payload)
        track_id = parsed.track_id

        if isinstance(data.get("lyricOffsetMs"), (int, float)):
            self.offset_ms = int(data["lyricOffsetMs"])

        if track_id is None:
            return False
        if self.track_id is not None and track_id != self.track_id:
            # 歌词来自其他歌曲（切歌竞态），先缓存但暂不显示
            self.cache[track_id] = parsed
            return False
        if self.track_id is None:
            self.cache[track_id] = parsed
            return False

        self.lyrics = parsed
        self.cache[track_id] = parsed
        self.lyric_available = parsed.available
        self.lyric_line_count = len(parsed.lines)
        self.need_lyrics_fetch = False
        return True

    def apply_lyric_offset_event(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        track_id = data.get("trackId")
        if track_id is not None and self.track_id is not None:
            if str(track_id) != self.track_id:
                return
        offset = data.get("offsetMs")
        if isinstance(offset, (int, float)) and not isinstance(offset, bool):
            self.offset_ms = max(
                -LYRIC_OFFSET_LIMIT_MS,
                min(LYRIC_OFFSET_LIMIT_MS, int(offset)),
            )

    def apply_lyrics_payload(self, payload: Any) -> bool:
        """应用 GET /api/lyrics 的响应。返回是否接受了该歌词。"""
        parsed = parse_lyrics_payload(payload)
        if parsed.track_id and self.track_id and parsed.track_id != self.track_id:
            # 切歌竞态：缓存但丢弃
            self.cache[parsed.track_id] = parsed
            return False
        if self.track_id is None:
            if parsed.track_id:
                self.cache[parsed.track_id] = parsed
            return False

        track_id = self.track_id
        parsed.track_id = track_id
        self.lyrics = parsed
        self.cache[track_id] = parsed
        self.offset_ms = max(
            -LYRIC_OFFSET_LIMIT_MS,
            min(LYRIC_OFFSET_LIMIT_MS, parsed.offset_ms),
        )
        self.lyric_available = parsed.available
        self.lyric_line_count = len(parsed.lines)
        self.need_lyrics_fetch = False
        return True

    def mark_lyrics_stale(self) -> None:
        if self.track_id:
            self.need_lyrics_fetch = True

    # ------------------------------------------------------------ 位置/歌词
    def get_position_ms(self, now: float | None = None) -> float:
        if now is None:
            now = time.monotonic()
        position = self._anchor_pos
        if self.playing and self.speed > 0:
            position += (now - self._anchor_time) * 1000.0 * self.speed
        if self.duration_ms > 0:
            position = min(position, float(self.duration_ms))
        return max(0.0, position)

    def get_effective_position_ms(self, now: float | None = None) -> float:
        return self.get_position_ms(now) + self.offset_ms

    def mark_unavailable(self) -> None:
        """HTTP 与 WS 都无法连接播放器时调用：冻结进度并标记离线。"""
        if self.playing:
            self._anchor_pos = self.get_position_ms()
            self._anchor_time = time.monotonic()
        self.player_available = False
        self.playing = False
        self.state = "offline"
        self.need_lyrics_fetch = False

    def get_current_index(self, now: float | None = None) -> int:
        if not self.lyrics or not self.lyrics.lines:
            return -1
        return find_line_index(self.lyrics.lines, self.get_effective_position_ms(now))

    def get_view(self, now: float | None = None) -> dict[str, Any]:
        if now is None:
            now = time.monotonic()
        position = self.get_position_ms(now)
        effective = position + self.offset_ms
        lines = self.lyrics.lines if self.lyrics else []
        index = find_line_index(lines, effective) if lines else -1
        current = lines[index] if 0 <= index < len(lines) else None

        next_line = None
        if lines:
            if index + 1 < len(lines):
                next_line = lines[index + 1]
            elif index < 0:
                next_line = lines[0]

        word_index = -1
        if current is not None:
            if self.lyrics and self.lyrics.word_timed:
                word_index = find_word_index(current, effective)
            elif current.words:
                word_index = find_word_index(current, effective)

        track = self.track or {}
        artists = track.get("artists") if isinstance(track.get("artists"), list) else []
        artist_names = [
            item.get("name")
            for item in artists
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]

        return {
            "track": track,
            "track_id": self.track_id,
            "title": track.get("title") if isinstance(track.get("title"), str) else "",
            "artists": artist_names,
            "album": (track.get("album") or {}).get("name")
            if isinstance(track.get("album"), dict)
            else "",
            "state": self.state,
            "playing": self.playing,
            "player_available": self.player_available,
            "position_ms": position,
            "duration_ms": self.duration_ms,
            "offset_ms": self.offset_ms,
            "effective_position_ms": effective,
            "lyrics": self.lyrics,
            "has_lyrics": bool(lines),
            "lyric_available": self.lyric_available,
            "lyric_line_count": self.lyric_line_count,
            "need_lyrics_fetch": self.need_lyrics_fetch,
            "current_index": index,
            "current_line": current,
            "next_line": next_line,
            "word_index": word_index,
            "lyric_status": self.lyric_status(),
        }

    def lyric_status(self) -> str:
        if not self.player_available:
            return "未连接播放器"
        if not self.track_id:
            return "无歌曲"
        if self.need_lyrics_fetch:
            return "加载中"
        if self.lyrics is not None and self.lyrics.lines:
            info = f"已加载 {len(self.lyrics.lines)} 行"
            if self.lyrics.source_format:
                info += f" ({self.lyrics.source_format})"
            if self.lyrics.word_timed:
                info += " 逐字"
            return info
        if self.lyric_available is False:
            return "暂无歌词"
        if self.lyric_available is True:
            return "加载中"
        return "未加载"

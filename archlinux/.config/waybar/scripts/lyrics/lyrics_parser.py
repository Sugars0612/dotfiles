"""SPlayer-Next 歌词解析（依据真实 /api/lyrics 响应结构）。

真实响应结构：
{
  "trackId": "1958430831",
  "lyric": [
    {
      "words": [{"word": "...", "startTime": 22760, "endTime": 23030}, ...],
      "translatedLyric": "",
      "romanLyric": "",
      "startTime": 22760,
      "endTime": 25320,
      "isBG": false,
      "isDuet": false,
      "language": "zh-CN"
    }, ...
  ],
  "source": {"source": "online", "format": "yrc", "platform": "netease", "wordTimed": true},
  "lyricOffsetMs": 0
}

API 返回的已是解析后的结构化歌词，原始格式（LRC/QRC/YRC/TTML 等）由
source.format 标识，统一归一为行 + 逐字时间轴。这里不猜测额外字段。
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Word:
    text: str
    start: int
    end: int


@dataclass
class LyricLine:
    start: int
    end: int
    words: list[Word] = field(default_factory=list)
    translated: str = ""
    roman: str = ""
    is_bg: bool = False
    is_duet: bool = False
    language: str = ""

    @property
    def text(self) -> str:
        return "".join(word.text for word in self.words)


@dataclass
class Lyrics:
    track_id: str | None
    lines: list[LyricLine] = field(default_factory=list)
    source_name: str | None = None
    source_format: str | None = None
    platform: str | None = None
    word_timed: bool = False
    offset_ms: int = 0

    @property
    def format(self) -> str:
        return (self.source_format or "unknown").lower()

    @property
    def available(self) -> bool:
        return bool(self.lines)


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    return default


def _to_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_word(raw: Any, line_start: int, line_end: int) -> Word | None:
    if not isinstance(raw, dict):
        return None
    text = _to_str(raw.get("word"))
    start = _to_int(raw.get("startTime"), line_start)
    end = _to_int(raw.get("endTime"), line_end if line_end else start)
    if end < start:
        end = start
    return Word(text=text, start=start, end=end)


def parse_lyric_line(raw: Any) -> LyricLine | None:
    if not isinstance(raw, dict):
        return None

    start = _to_int(raw.get("startTime"), 0)
    end = _to_int(raw.get("endTime"), start)
    if end < start:
        end = start

    words: list[Word] = []
    raw_words = raw.get("words")
    if isinstance(raw_words, list):
        for item in raw_words:
            word = _parse_word(item, start, end)
            if word is not None:
                words.append(word)

    line = LyricLine(
        start=start,
        end=end,
        words=words,
        translated=_to_str(raw.get("translatedLyric")),
        roman=_to_str(raw.get("romanLyric")),
        is_bg=bool(raw.get("isBG", False)),
        is_duet=bool(raw.get("isDuet", False)),
        language=_to_str(raw.get("language")),
    )
    # 没有任何文本的行（空行/占位）直接丢弃
    if not line.text:
        return None
    return line


def parse_lyrics_payload(payload: Any) -> Lyrics:
    """把 /api/lyrics 响应或 WS lyric 事件数据解析为 Lyrics。"""
    if not isinstance(payload, dict):
        return Lyrics(track_id=None)

    track_id = payload.get("trackId")
    if track_id is not None:
        track_id = str(track_id)

    raw_lines = payload.get("lyric")
    lines: list[LyricLine] = []
    if isinstance(raw_lines, list):
        for item in raw_lines:
            line = parse_lyric_line(item)
            if line is not None:
                lines.append(line)
    # 稳定按开始时间排序，便于二分匹配
    lines.sort(key=lambda line: line.start)

    source = payload.get("source")
    source_name = source_format = platform = None
    word_timed = False
    if isinstance(source, dict):
        source_name = _to_str(source.get("source")) or None
        source_format = _to_str(source.get("format")) or None
        platform = _to_str(source.get("platform")) or None
        word_timed = bool(source.get("wordTimed", False))

    return Lyrics(
        track_id=track_id,
        lines=lines,
        source_name=source_name,
        source_format=source_format,
        platform=platform,
        word_timed=word_timed,
        offset_ms=_to_int(payload.get("lyricOffsetMs"), 0),
    )


def find_line_index(lines: list[LyricLine], time_ms: float) -> int:
    """返回 startTime <= time_ms 的最后一行下标；没有则 -1。"""
    if not lines:
        return -1
    starts = [line.start for line in lines]
    return bisect_right(starts, time_ms) - 1


def find_word_index(line: LyricLine, time_ms: float) -> int:
    """返回当前逐字下标（start <= time_ms 的最后一个）；没有则 -1。"""
    if not line.words:
        return -1
    result = -1
    for index, word in enumerate(line.words):
        if word.start <= time_ms:
            result = index
        else:
            break
    return result


# 日文假名（平假名/片假名/半角片假名）与汉字
KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9d]")
HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
JAPANESE_LANG_RE = re.compile(r"^(ja|jp)([-_]|$)", re.IGNORECASE)


def is_japanese_line(line: LyricLine) -> bool:
    """判断一行歌词是否为日语（language 标记或包含假名）。"""
    if JAPANESE_LANG_RE.match((line.language or "").strip()):
        return True
    return bool(KANA_RE.search(line.text))


def is_japanese_lyrics(lines: list[LyricLine]) -> bool:
    """判断整首歌是否包含日语歌词（任一行满足即可）。"""
    return any(is_japanese_line(line) for line in lines)


def chinese_translation(line: LyricLine) -> str:
    """返回中文翻译文本；翻译为空、含假名或不是中文时返回空字符串。"""
    text = (line.translated or "").strip()
    if not text:
        return ""
    if KANA_RE.search(text):
        return ""
    if not HAN_RE.search(text):
        return ""
    return text

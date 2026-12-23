# SPlayer-Next Lyrics API Reader

独立 Python 程序，通过 SPlayer-Next **官方 HTTP API** 与 **WebSocket API** 读取当前歌曲与实时歌词。

- 不使用 MPRIS、playerctl、本地歌词文件或第三方歌词服务。
- **不修改** Waybar 任何配置/CSS/模块、MPRIS、Niri 配置，也不创建桌面歌词窗口。
- 仅使用 Python 标准库，无需安装第三方包。

## 文件

| 文件 | 职责 |
| --- | --- |
| `api_client.py` | HTTP 客户端（`/api/now-playing`、`/api/status`、`/api/lyrics`、`/api/info`），超时 + 指数退避重试 |
| `websocket_client.py` | 纯标准库 RFC6455 WebSocket 客户端，自动重连、心跳、事件回调 |
| `lyrics_parser.py` | 解析真实歌词结构（行 + `words` 逐字时间轴），支持 `translatedLyric` / `romanLyric` |
| `lyrics_sync.py` | 歌词缓存、切歌检测、当前行/下一句匹配、播放暂停进度外推、`lyricOffsetMs` 偏移 |
| `main.py` | 终端实时显示程序 |
| `tests.py` | unittest 自测（本地 mock，不依赖播放器） |
| `requirements.txt` | 依赖说明（无第三方依赖） |

## 运行

```bash
cd ~/.config/waybar/scripts/lyrics
python main.py
```

实时显示：

- 当前歌曲名称 / 歌手
- 播放状态（播放、暂停、停止、加载）
- 当前播放进度与进度条
- 当前歌词（逐字格式会高亮当前字）
- 下一句歌词
- 翻译与音译（API 有提供时）
- 歌词格式/行数/WS/HTTP 连接状态

按 `Ctrl+C` 退出。暂停时保留当前歌词；切歌后自动更新。

### 常用参数

```bash
python main.py --once          # 只输出一次当前状态（无 ANSI 转义）
python main.py --check-ws      # 探测 WebSocket 是否可用并等待 hello
python main.py --no-ws         # 禁用 WebSocket，仅 HTTP 轮询
python main.py --poll 0.5      # HTTP 轮询间隔（秒）
python main.py --url http://127.0.0.1:14558 --ws-url ws://127.0.0.1:14558/ws
python main.py --no-color      # 禁用颜色/清屏
```

## 数据来源（真实 API 结构）

### HTTP

- `GET /api/now-playing`
  ```json
  {
    "track": {"id": "1958430831", "title": "...", "artists": [{"name": "..."}],
              "album": {"name": "..."}, "duration": 211895},
    "position": 132000, "playing": true, "state": "playing", "speed": 1,
    "lyricOffsetMs": 0, "lyricAvailable": true, "lyricLineCount": 70,
    "liked": false, "sendTimestamp": 1797986962403
  }
  ```
- `GET /api/status`
  ```json
  {"state": "playing", "position": 132048, "duration": 211895,
   "volume": 1, "isFinished": false, "currentIndex": 7}
  ```
- `GET /api/lyrics`
  ```json
  {
    "trackId": "1958430831",
    "lyric": [
      {
        "words": [{"word": "孤", "startTime": 22760, "endTime": 23030}],
        "translatedLyric": "", "romanLyric": "",
        "startTime": 22760, "endTime": 25320,
        "isBG": false, "isDuet": false, "language": "zh-CN"
      }
    ],
    "source": {"source": "online", "format": "yrc", "platform": "netease", "wordTimed": true},
    "lyricOffsetMs": 0
  }
  ```

API 返回的歌词已是结构化行/逐字数据；`source.format` 标识原始格式（实测为 `yrc`，LRC/QRC/TTML 等由服务端统一解析后返回同一结构）。

### WebSocket

`ws://127.0.0.1:14558/ws`

- 连接后服务器推送 `{"kind":"hello","clients":N}`。
- 事件消息：`{"kind":"event","type":..., ...}`，客户端处理：
  - `status`：`data = {state, position, duration, volume, speed, isFinished}`（状态变化时）
  - `track`：`data = {"track": {...}}`
  - `lyric`：`data = {"source": {...}, "lyric": [...]}`
  - `lyricOffset`：`data = {"trackId": ..., "offsetMs": ...}`
  - `transition` / `ended`：触发立即刷新
- 服务器过滤高频 `position` / `fftData` 事件，因此**实时进度通过 HTTP 轮询**与本地按 `speed` 外推结合。
- 若 WebSocket 未启用，`/ws` 返回 `403`；程序会提示并在终端显示，继续使用 HTTP 轮询，同时自动重连。

## 状态检测与 SPlayer-Next 未运行

- 实时模式中每 `--poll` 秒（默认 1s）请求 `GET /api/now-playing`；若失败则回退请求 `GET /api/status`。
- WebSocket 事件（`status`/`track`/`lyric`/`lyricOffset`）会即时更新状态，并通过断线自动重连（1s 指数退避至 30s）。
- 若 HTTP 的 now-playing 与 status 都失败，认为 SPlayer-Next 未运行或外部 API 不可用：
  - 终端显示 `SPlayer-Next 未运行 / 等待连接`，冻结当前进度，不再本地外推；
  - 继续按轮询间隔重试，同时 WebSocket 继续自动重连；
  - SPlayer-Next 启动且 API 恢复后，下一轮询自动恢复正常显示。
- 播放状态更新时会立即触发一次 HTTP 刷新；本地进度按 `speed` 外推，暂停/停止时冻结。

## 同步语义

- 当前行：`startTime <= position + lyricOffsetMs` 的最后一行。
- `lyricOffsetMs` 为正值表示歌词提前，即 `effective_position = position + offset`，范围限制在 ±60000ms。
- 播放中本地外推：`position + (now - anchor_time) * speed`，并限制不超过 `duration`；暂停/停止时冻结位置。
- 切歌时重置进度锚点、偏移与歌词状态，按 `trackId` 使用缓存；若 `/api/now-playing` 的 `lyricAvailable` 为真且缓存缺失或行数不匹配，则重新拉取 `/api/lyrics`。
- 切歌竞态：其他 `trackId` 的歌词响应会被缓存但不显示。
- 无歌词：`lyricAvailable=false` 时清空当前歌词并显示"暂无歌词"。

## 测试

```bash
cd ~/.config/waybar/scripts/lyrics
python3 -m unittest -v tests.py
```

覆盖：歌词解析、逐行/逐字匹配、偏移方向、暂停冻结、切歌与缓存、竞态歌词丢弃、无歌词、HTTP 重试与 4xx 不重试、WebSocket hello 与断线自动重连。

## 排错

1. `GET http://127.0.0.1:14558/api/now-playing: ...` 连接失败：确认 SPlayer-Next 正在运行，并已开启「外部 API」（`GET /api/info` 可用）。
2. `WebSocket 被拒绝（403）`：到 SPlayer-Next 设置 → 外部 API 中开启 WebSocket（配置文件字段 `externalApi.wsEnabled = true`，端口默认 14558）。未开启时程序自动退回 HTTP 轮询。
3. 歌词一直"加载中"：检查 `GET /api/lyrics` 返回的 `trackId` 是否与当前歌曲一致，以及 `source.wordTimed` 是否为 true。
4. 无歌词：确认当前歌曲在 SPlayer-Next 内本身有歌词（`lyricAvailable`）。

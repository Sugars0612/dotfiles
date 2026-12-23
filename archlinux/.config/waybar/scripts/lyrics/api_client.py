"""SPlayer-Next 外部 HTTP API 客户端（仅使用标准库）。

依据真实接口结构实现：
- GET /api/now-playing
- GET /api/status
- GET /api/lyrics
- GET /api/info
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:14558"


class APIError(RuntimeError):
    """HTTP API 请求失败。"""


class SPlayerAPIClient:
    """SPlayer-Next HTTP API 客户端，带失败重试与超时。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 3.0,
        retries: int = 3,
        backoff: float = 0.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.backoff = backoff

    def _request_json(self, path: str, attempts: int | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        attempts = self.retries if attempts is None else max(1, int(attempts))
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                req = urllib.request.Request(
                    url,
                    method="GET",
                    headers={"Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise APIError(f"GET {url}: 响应不是 JSON 对象")
                return data
            except urllib.error.HTTPError as err:
                try:
                    body = err.read().decode("utf-8", errors="replace")
                except Exception:
                    body = ""
                detail = f"GET {url}: HTTP {err.code}"
                if body:
                    detail += f" {body[:200]}"
                last_error = APIError(detail)
                # 4xx（除 429）通常是参数/状态问题，无需重试
                if 400 <= err.code < 500 and err.code != 429:
                    raise last_error from err
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as err:
                last_error = APIError(f"GET {url}: {err}")

            if attempt < attempts:
                time.sleep(min(self.backoff * (2 ** (attempt - 1)), 8.0))

        assert last_error is not None
        raise last_error

    def get_now_playing(self, attempts: int | None = None) -> dict[str, Any]:
        return self._request_json("/api/now-playing", attempts=attempts)

    def get_status(self, attempts: int | None = None) -> dict[str, Any]:
        return self._request_json("/api/status", attempts=attempts)

    def get_lyrics(self, attempts: int | None = None) -> dict[str, Any]:
        return self._request_json("/api/lyrics", attempts=attempts)

    def get_info(self, attempts: int | None = None) -> dict[str, Any]:
        return self._request_json("/api/info", attempts=attempts)

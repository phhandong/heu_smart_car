from __future__ import annotations

import threading
import time
from typing import Any


class ComplianceError(RuntimeError):
    """请求违反合规策略（如需要登录态但未开启）时抛出。"""


class RateLimiter:
    """进程内的每键最小间隔限流，避免对目标站点造成压力。"""

    def __init__(self, min_interval_seconds: float):
        self._min = max(0.0, float(min_interval_seconds))
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, key: str) -> None:
        if self._min <= 0:
            return
        with self._lock:
            now = time.monotonic()
            last = self._last.get(key, 0.0)
            delta = now - last
            if delta < self._min:
                time.sleep(self._min - delta)
            self._last[key] = time.monotonic()


class Compliance:
    """把 defaults 里的合规约束集中成一处判断点。"""

    def __init__(self, defaults: dict[str, Any]):
        self.public_only: bool = bool(defaults.get("public_only", True))
        self.allow_login_state: bool = bool(defaults.get("allow_login_state", False))
        self.default_limit: int = int(defaults.get("limit", 20))
        self.max_limit: int = int(defaults.get("max_limit", 100))
        self.limiter = RateLimiter(defaults.get("min_interval_seconds", 3.0))

    def clamp_limit(self, limit: int) -> int:
        return max(1, min(int(limit), self.max_limit))

    def guard_login_state(self, needs_login: bool, platform: str) -> None:
        if needs_login and not self.allow_login_state:
            raise ComplianceError(
                f"{platform} 该请求需要登录态，但 defaults.allow_login_state=false。"
                "如确为个人研究且已理解风险，请在 config 中显式开启。"
            )

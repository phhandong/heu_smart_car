from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class FetchRequest:
    """一次获取请求。所有适配器都消费同一种请求。"""

    platform: str
    mode: str = "search"  # search / detail / creator / feed / trending
    query: str = ""  # 关键词、URL、ID 或 RSSHub 路由，随 mode 而定
    limit: int = 20
    options: dict[str, Any] = field(default_factory=dict)

    def normalized(self) -> "FetchRequest":
        return FetchRequest(
            platform=self.platform.strip().lower(),
            mode=self.mode.strip().lower(),
            query=self.query.strip(),
            limit=max(1, int(self.limit)),
            options=dict(self.options),
        )


@dataclass
class Item:
    """跨平台统一内容条目。未知字段一律进 raw，不丢信息。"""

    platform: str
    kind: str  # post / video / article / answer / repo / feed_entry / comment / creator
    id: str = ""
    url: str = ""
    title: str = ""
    author: str = ""
    author_id: str = ""
    content: str = ""
    published_at: str = ""
    stats: dict[str, Any] = field(default_factory=dict)
    media: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    source_adapter: str = ""
    fetched_at: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def stamp(self, adapter: str) -> "Item":
        self.source_adapter = adapter
        if not self.fetched_at:
            self.fetched_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FetchResult:
    """一次获取的结果包，无论成败都返回，便于编排层统一处理。"""

    request: FetchRequest
    items: list[Item] = field(default_factory=list)
    ok: bool = True
    error: str = ""
    adapter: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "adapter": self.adapter,
            "platform": self.request.platform,
            "mode": self.request.mode,
            "query": self.request.query,
            "count": len(self.items),
            "items": [it.to_dict() for it in self.items],
        }

    @classmethod
    def failure(cls, request: FetchRequest, error: str, adapter: str = "") -> "FetchResult":
        return cls(request=request, items=[], ok=False, error=error, adapter=adapter)


@dataclass
class AggregateResult:
    """跨平台聚合结果：保留每个平台各自的成败，另给出去重后的合并条目。"""

    query: str
    mode: str
    platforms: list[str]
    results: dict[str, FetchResult] = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    workers: int = 1

    @property
    def items(self) -> list[Item]:
        from src.core.merge import merge_items

        grouped = {p: r.items for p, r in self.results.items()}
        return merge_items(grouped, self.platforms)

    @property
    def ok(self) -> bool:
        return any(r.ok for r in self.results.values())

    def to_dict(self) -> dict[str, Any]:
        items = self.items
        by_platform = {
            platform: {
                "ok": result.ok,
                "error": result.error,
                "adapter": result.adapter,
                "count": len(result.items),
            }
            for platform, result in self.results.items()
        }
        return {
            "ok": self.ok,
            "error": "",
            "query": self.query,
            "mode": self.mode,
            "platforms": self.platforms,
            "workers": self.workers,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "count": len(items),
            "by_platform": by_platform,
            "errors": [
                {"platform": p, "error": r.error}
                for p, r in self.results.items()
                if not r.ok
            ],
            "items": [it.to_dict() for it in items],
        }

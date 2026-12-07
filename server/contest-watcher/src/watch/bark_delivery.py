"""Coordinate Bark configuration and a single durable notification worker."""

from __future__ import annotations

import logging
import threading
import unicodedata
from datetime import datetime, timedelta, timezone

from src.watch.bark import BarkClient, BarkError, BarkSettings, Settings, parse_device_key
from src.watch.bark_outbox import Outbox
from src.watch.collector import canonical_url


LOG = logging.getLogger("info-hub-watch.bark")
BEIJING = timezone(timedelta(hours=8))
DIGEST_BODY_BYTES = 1750


def _date(stamp: str | None) -> datetime | None:
    if not stamp or not isinstance(stamp, str):
        return None
    try:
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(BEIJING)
    except (ValueError, OverflowError):
        return None


def _name(event: dict) -> str:
    # Keep each entry on one line; control characters and extra whitespace
    # from article titles otherwise distort the body or inflate its payload.
    raw = event["display_name"] or event["title"] or "已监控网页"
    filtered = "".join(" " if unicodedata.category(char) == "Cc" else char for char in raw)
    return " ".join(filtered.split()) or "已监控网页"


def _clip(value: str, limit: int) -> str:
    data = value.encode("utf-8")
    if len(data) <= limit:
        return value
    return data[:limit - len("…".encode("utf-8"))].decode("utf-8", errors="ignore") + "…"


class Delivery:
    def __init__(self, settings: Settings, outbox: Outbox, client: BarkClient):
        self.settings = settings
        self.outbox = outbox
        self.client = client
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._error = ""
        try:
            self._config = settings.load()
        except BarkError as exc:
            self._config = BarkSettings()
            self._error = str(exc)
        if self._config.enabled:
            outbox.arm()
        elif outbox.is_armed():
            outbox.disarm()

    def status(self) -> dict:
        with self._lock:
            return {"enabled": self._config.enabled, "configured": bool(self._config.key), "error": self._error}

    def configure(self, enabled: bool, url: str | None = None) -> dict:
        if type(enabled) is not bool or (url is not None and not isinstance(url, str)):
            raise BarkError("Bark 设置格式无效。")
        with self._lock:
            key = parse_device_key(url) if url else self._config.key
            desired = BarkSettings(enabled, key)
            if desired.enabled and not desired.key:
                raise BarkError("请先填写 Bark App 提供的推送地址。")
            self.settings.save(desired)
            if not desired.enabled or (self._config.enabled and key != self._config.key):
                self.outbox.disarm()
            if desired.enabled:
                self.outbox.arm()
            self._config, self._error = desired, ""
            self.notify()
            return self.status()

    def test(self) -> None:
        with self._lock:
            if not self._config.key:
                raise BarkError("请先保存 Bark 推送地址。")
            self.client.send(self._config.key, title="Bark 推送测试", body="info-hub 本地网页追踪的测试通知。")

    def notify(self) -> None:
        self._wake.set()

    @staticmethod
    def _notification(event: dict) -> dict:
        name = _name(event)[:100]
        date = _date(event.get("updated_at")) or _date(event["checked_at"])
        body = ("更新时间：" + date.strftime("%m月%d日 %H:%M（北京时间）") if date
                else "检测到网页正文更新。")
        try:
            url = canonical_url(event["url"])
        except ValueError:
            url = None
        return {"title": f"网页更新｜{name}", "body": body, "url": url}

    @classmethod
    def _delivery_notification(cls, events: list[dict]) -> dict:
        by_target = {event["target_id"]: event for event in events}
        total = len(by_target)
        if total == 1:
            return cls._notification(next(iter(by_target.values())))

        latest_check = max((date for event in events if (date := _date(event["checked_at"]))), default=None)
        lines = ["检测时间：" + latest_check.strftime("%m月%d日 %H:%M（北京时间）")] if latest_check else []
        for shown, event in enumerate(by_target.values()):
            line = "• " + _clip(_name(event), 140)
            remaining = total - shown - 1
            trailer = f"另有 {remaining} 个网页更新，请查看追踪页。" if remaining else ""
            candidate = "\n".join(lines + [line] + ([trailer] if trailer else []))
            if len(candidate.encode("utf-8")) > DIGEST_BODY_BYTES:
                lines.append(f"另有 {total - shown} 个网页更新，请查看追踪页。")
                break
            lines.append(line)
        return {"title": f"网页更新｜{total} 个网页有更新", "body": "\n".join(lines)}

    def drain_once(self) -> bool:
        with self._lock:
            if not self._config.enabled or not self._config.key:
                return False
            events = self.outbox.pending_delivery()
            if not events:
                return False
            try:
                self.client.send(self._config.key, **self._delivery_notification(events))
            except BarkError as exc:
                self._error = str(exc)
                self.outbox.mark_delivery(events, success=False, retryable=exc.retryable)
                LOG.warning("Bark notification not confirmed for %s event(s) starting at check #%s: %s",
                            len(events), events[0]["id"], self._error)
            else:
                self.outbox.mark_delivery(events, success=True)
                self._error = ""
            return True

    def loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self._wake.clear()
            try:
                processed = self.drain_once()
            except Exception:
                LOG.error("Bark notification queue is temporarily unavailable.")
                processed = False
            if processed:
                stop.wait(5)
            else:
                self._wake.wait(10)

    def close(self) -> None:
        self.client.close()

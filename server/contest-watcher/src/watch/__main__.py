from __future__ import annotations

import argparse
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from src.watch.bark import BarkClient, BarkError, Settings
from src.watch.bark_delivery import Delivery
from src.watch.bark_outbox import Outbox
from src.watch.collector import Collector, Observation, REQUEST_INTERVAL_SECONDS, canonical_url
from src.watch.schedule import CheckSchedule
from src.watch.store import Store


ROOT = Path(__file__).resolve().parents[2]
PAGE = Path(__file__).with_name("index.html")
CONTEST_CATALOG = ROOT / "config" / "watch_smartcar22.json"
WATCH = re.compile(r"/api/watches/([1-9][0-9]{0,17})(?:/(read|check|rename)|/versions/([1-9][0-9]{0,17}))?\Z")
DEMO_KEY = "demo:csdn:info-hub-watch"
DEMO_TITLE = "示例：本地知识库搭建指南"
DEMO_CONTENT = (
    "准备工作\n安装 Python 3.11，创建项目目录。\n下载旧版示例压缩包。\n启动服务\n在终端执行 python app.py。",
    "准备工作\n安装 Python 3.11，创建项目目录。\n启动服务\n在终端执行 python app.py。\n首次启动前，备份现有数据。",
    "准备工作\n安装 Python 3.11，创建项目目录。\n启动服务\n在终端执行 python -m app。\n首次启动前，备份现有数据。\n浏览器打开本地工作台。",
)
LOG = logging.getLogger("info-hub-watch")
SWEEP_RETRY_DELAYS = (60, 120)


class APIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Watcher:
    def __init__(self, store: Store, collector: Collector, interval: int, *, bark: Delivery | None = None,
                 schedule: CheckSchedule | None = None, retry_delays: tuple[float, ...] = SWEEP_RETRY_DELAYS):
        self.store = store
        self.collector = collector
        self.interval = interval
        self.bark = bark
        self.schedule = schedule
        self.retry_delays = retry_delays
        self._check_lock = threading.RLock()
        self._demo_lock = threading.Lock()
        self._sweep_lock = threading.Lock()
        self._manual_sweep: threading.Thread | None = None
        self._sweep_state = {"id": 0, "state": "idle", "source": None, "total": 0, "checked": 0,
                             "changed": 0, "failed": 0, "skipped": 0, "error": "",
                             "started_at": None, "finished_at": None, "phase": None,
                             "initial_failed": 0, "recovered": 0, "retry_pass": 0,
                             "retry_limit": len(retry_delays), "retry_checked": 0, "retry_total": 0,
                             "retry_attempts": 0, "retry_next_at": None}
        self.stop = threading.Event()
        self.wake = threading.Event()
        self._groups = contest_groups()

    def directory(self) -> list[dict]:
        rows = self.store.list()
        groups: dict[str, list[dict]] = {}
        for row in rows:
            key = self._groups.get(row["url"])
            if key:
                row["group_key"] = key
                if not row["priority"]:
                    groups.setdefault(key, []).append(row)
        result = []
        done = set()
        for row in rows:
            key = row.get("group_key")
            if row["priority"] or not key:
                result.append(row)
            elif key not in done:
                done.add(key)
                result.extend(sorted(groups[key], key=lambda item: item["category"] != "rules"))
        return result

    def add(self, url: str, confirmed: bool) -> dict:
        if confirmed is not True:
            raise APIError(400, "请先确认该文章允许自动读取与本地保存。")
        try:
            watch = self.store.add(canonical_url(url))
        except ValueError as exc:
            raise APIError(400, str(exc)) from exc
        self.wake.set()
        return watch

    def demo(self) -> dict:
        with self._demo_lock:
            watch = self.store.add(DEMO_KEY, title=DEMO_TITLE, is_demo=True)
            observed = datetime.now(timezone.utc)
            for i, content in enumerate(DEMO_CONTENT, start=1):
                if watch["latest_version"] < i:
                    watch = self.store.record(watch["id"], title=DEMO_TITLE, content=content,
                                              detected_at=observed - timedelta(hours=(4 - i) * 4))
            return watch

    def enable(self, ids: list[int], confirmed: bool) -> dict:
        if confirmed is not True:
            raise APIError(400, "请先确认这些文章允许自动读取与在本机保存正文。")
        if (not isinstance(ids, list) or not 0 < len(ids) <= 500
                or any(type(id) is not int or not 0 < id < 10**18 for id in ids)):
            raise APIError(400, "监控条目编号无效。")
        result = self.store.enable(ids)
        self.wake.set()
        return {"enabled": result}

    def check(self, id: int, *, wait: bool = False, refresh_format: bool = False,
              notify_bark: bool = True) -> dict | None:
        return self._check_once(id, wait=wait, refresh_format=refresh_format, notify_bark=notify_bark)[0]

    def _check_once(self, id: int, *, wait: bool = False, refresh_format: bool = False,
                    notify_bark: bool = True) -> tuple[dict | None, Observation | None]:
        if not self._check_lock.acquire(blocking=wait):
            raise APIError(409, "正在检查其他网页，请稍后再试。")
        try:
            watch = self.store.get(id)
            if watch is None:
                return None, None
            if watch["is_demo"]:
                with self._demo_lock:
                    next_version = self.store.get(id)["latest_version"] + 1
                    sample = DEMO_CONTENT[-1] + f"\n演示补充：这是本地生成的 v{next_version}，没有访问源站。"
                    return self.store.record(id, title=DEMO_TITLE, content=sample), None
            if not watch["archive_enabled"]:
                raise APIError(409, "此条目正在等待正文保存许可确认。")
            options = {"require_open_license": True} if watch["archive_basis"] == "license" else {}
            observation = self.collector.check(watch["url"], etag=None if refresh_format else watch["etag"],
                                               last_modified=None if refresh_format else watch["last_modified"], **options)
            item = observation.item
            saved = self.store.record(id, title=item.title if item else "", content=item.content if item else "",
                                      outcome=observation.outcome, error=observation.error,
                                      http_status=observation.http_status, etag=observation.etag,
                                      last_modified=observation.last_modified,
                                      article_html=item.raw.get("article_html", "") if item else "",
                                      source_updated_at=item.raw.get("source_updated_at", "") if item else "")
            if notify_bark and self.bark and saved and saved["latest_version"] > max(1, watch["latest_version"]):
                self.bark.notify()
            return saved, observation
        finally:
            self._check_lock.release()

    def sweep_status(self) -> dict:
        with self._sweep_lock:
            return dict(self._sweep_state)

    def _reserve_sweep(self, source: str) -> int | None:
        # The caller holds _sweep_lock. A queued run also owns the next round.
        if self._sweep_state["state"] in {"queued", "running"} or self.stop.is_set():
            return None
        job_id = self._sweep_state["id"] + 1
        self._sweep_state.update(id=job_id, state="queued", source=source, total=0, checked=0,
                                 changed=0, failed=0, skipped=0, error="", started_at=None, finished_at=None,
                                 phase=None, initial_failed=0, recovered=0, retry_pass=0, retry_checked=0,
                                 retry_total=0, retry_attempts=0, retry_next_at=None)
        return job_id

    def start_manual_sweep(self) -> dict:
        with self._sweep_lock:
            if self.stop.is_set():
                raise APIError(503, "服务正在停止，请稍后重试。")
            if self._reserve_sweep("manual") is not None:
                self._manual_sweep = threading.Thread(target=self._run_sweep, name="info-hub-watch-manual", daemon=True)
                self._manual_sweep.start()
            return dict(self._sweep_state)

    def sweep(self) -> None:
        with self._sweep_lock:
            job = self._reserve_sweep("scheduled")
        if job is not None:
            self._run_sweep()

    def _retry_sweep_failures(self, pending: list[int], rows: dict, missing_format: set[int]) -> bool:
        """Retry only transient failures after all first attempts, within the same digest."""
        in_backoff = getattr(self.collector, "in_backoff", lambda: False)
        for retry_pass, delay in enumerate(self.retry_delays, 1):
            if not pending:
                break
            with self._sweep_lock:
                self._sweep_state.update(phase="retry_wait", retry_pass=retry_pass, retry_checked=0,
                                         retry_total=len(pending), retry_next_at=(datetime.now(timezone.utc)
                                             + timedelta(seconds=delay)).isoformat())
            if self.stop.wait(delay):
                return False
            if in_backoff():
                # Never override the origin's Retry-After just to finish this round.
                break
            with self._sweep_lock:
                self._sweep_state.update(phase="retry", retry_next_at=None)
            next_pending = []
            for id in pending:
                if self.stop.is_set():
                    return False
                if in_backoff():
                    # Further requests would be suppressed; keep their original errors intact.
                    return True
                saved, observation = self._check_once(id, refresh_format=id in missing_format, notify_bark=False)
                with self._sweep_lock:
                    self._sweep_state["retry_checked"] += 1
                    self._sweep_state["retry_attempts"] += 1
                    if saved and saved["status"] == "active":
                        self._sweep_state["failed"] -= 1
                        self._sweep_state["recovered"] += 1
                        if saved["latest_version"] > max(1, rows[id]["latest_version"]):
                            self._sweep_state["changed"] += 1
                    elif observation and observation.retryable:
                        next_pending.append(id)
            pending = next_pending
        return not self.stop.is_set()

    def _run_sweep(self) -> None:
        error = ""
        try:
            # A single-article check must not interleave with this Bark digest.
            with self._check_lock:
                missing_format = set(self.store.html_pending_ids())
                rows = {w["id"]: w for w in self.store.list() if not w["is_demo"]}
                ids = [id for id in self.store.due_ids(0) if id in rows]
                with self._sweep_lock:
                    self._sweep_state.update(state="running", phase="initial", total=len(ids), skipped=len(rows) - len(ids),
                                             started_at=datetime.now(timezone.utc).isoformat())
                bark = self.bark
                if not ids:
                    return
                grouped = bark.outbox.begin_round() if bark else False
                if bark and not grouped:
                    raise RuntimeError("Another Bark round is still open.")
                try:
                    pending = []
                    for id in ids:
                        if self.stop.is_set():
                            error = "服务已停止，本轮检查未完成。"
                            break
                        saved, observation = self._check_once(id, refresh_format=id in missing_format, notify_bark=False)
                        with self._sweep_lock:
                            self._sweep_state["checked"] += 1
                            if not saved or saved["status"] != "active":
                                self._sweep_state["failed"] += 1
                                self._sweep_state["initial_failed"] += 1
                                if observation and observation.retryable:
                                    pending.append(id)
                            elif saved["latest_version"] > max(1, rows[id]["latest_version"]):
                                self._sweep_state["changed"] += 1
                    if not error and not self._retry_sweep_failures(pending, rows, missing_format):
                        error = "服务已停止，本轮检查未完成。"
                finally:
                    if bark:
                        bark.outbox.finish_round()
                        bark.notify()
        except Exception:
            error = "本轮检查中断，请查看本地服务日志。"
            LOG.exception("Watch sweep failed")
        finally:
            with self._sweep_lock:
                self._sweep_state.update(state="error" if error else "completed", error=error,
                                         phase=None, retry_next_at=None, finished_at=datetime.now(timezone.utc).isoformat())

    def wait_for_manual_sweep(self, timeout: float) -> None:
        with self._sweep_lock:
            worker = self._manual_sweep
        if worker is not None:
            worker.join(timeout=timeout)

    def schedule_status(self) -> dict:
        policy = {"request_interval_seconds": REQUEST_INTERVAL_SECONDS, "sweep_retry_delays_seconds": list(self.retry_delays)}
        if self.schedule is None:
            return {"interval_minutes": self.interval // 60, "start": None, "end": None, "next": None, **policy}
        start, end = self.schedule.minute_window()
        return {"interval_minutes": self.schedule.interval_minutes, "start": start, "end": end,
                "next": self.schedule.next_at(datetime.now(timezone.utc)).isoformat(), "timezone": "Asia/Shanghai", **policy}

    def scheduled_loop(self) -> None:
        assert self.schedule is not None
        target = self.schedule.next_at(datetime.now(timezone.utc))
        while not self.stop.is_set():
            now = datetime.now(timezone.utc)
            delta = (target - now).total_seconds()
            if delta > 0:
                self.stop.wait(min(delta, 30))
                continue
            # Do not replay missed slots after sleep, shutdown or a clock jump.
            if delta > -60:
                try:
                    self.sweep()
                except Exception:
                    LOG.exception("Scheduled check failed; next slot remains active.")
            target = self.schedule.next_at(max(datetime.now(timezone.utc), target + timedelta(microseconds=1)))

    def loop(self) -> None:
        if self.schedule is not None:
            self.scheduled_loop()
            return
        # Legacy text-only snapshots are enriched at most once per start. An
        # unchanged article keeps its history marker and read/unread position.
        try:
            for id in self.store.html_pending_ids():
                if self.stop.is_set():
                    return
                try:
                    self.check(id, wait=True, refresh_format=True)
                except APIError as exc:
                    if exc.status != 409:
                        raise
        except Exception:
            LOG.exception("Legacy article-format backfill failed; normal checks will continue.")
        while not self.stop.is_set():
            self.wake.clear()
            try:
                for id in self.store.due_ids(self.interval):
                    if self.stop.is_set():
                        return
                    try:
                        self.check(id)
                    except APIError as exc:
                        if exc.status != 409:
                            raise
            except Exception:
                LOG.exception("Background check failed; will retry on the next sweep.")
            self.wake.wait(timeout=15)


class LocalServer(ThreadingHTTPServer):
    def __init__(self, port: int, app: Watcher):
        self.app = app
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: LocalServer
    server_version = "InfoHubWatch/1.0"

    def setup(self) -> None:
        self.request.settimeout(35)
        super().setup()

    def log_message(self, format: str, *args) -> None:
        LOG.debug(format, *args)

    def _send(self, status: int, data: bytes, media: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                         "img-src 'self' data: https://csdnimg.cn https://*.csdnimg.cn; font-src 'self' data:; form-action 'self'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status: int, value: dict) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请求内容必须为 JSON。")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 8192:
                raise ValueError
            value = json.loads(self.rfile.read(n))
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError) as exc:
            raise APIError(400, "无效的请求数据。") from exc

    def _validate_local(self) -> None:
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update({"127.0.0.1", "localhost"})
        host = self.headers.get("Host", "").lower()
        if host not in hosts:
            raise APIError(403, "请使用本机地址打开页面。")
        if self.command == "POST":
            origin = self.headers.get("Origin")
            if self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"} or (
                origin is not None and origin != f"http://{host}"
            ):
                raise APIError(403, "拒绝非同源请求。")

    @staticmethod
    def _found(value: dict | None) -> dict:
        if value is None:
            raise APIError(404, "没有找到该网页或版本。")
        return value

    def _dispatch(self) -> None:
        try:
            self._validate_local()
            path = urlsplit(self.path).path
            app = self.server.app
            mutating = self.command == "POST"
            if not mutating and path in {"/", "/watch/csdn", "/watch/csdn/"}:
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif not mutating and path == "/api/schedule":
                self._json(200, app.schedule_status())
            elif path == "/api/check-all":
                if mutating:
                    self._body()
                    self._json(202, app.start_manual_sweep())
                else:
                    self._json(200, app.sweep_status())
            elif path == "/api/bark" and app.bark is not None:
                if mutating:
                    params = self._body()
                    try:
                        state = app.bark.configure(params.get("enabled"), params.get("url"))
                    except BarkError as exc:
                        raise APIError(400, str(exc)) from None
                else:
                    state = app.bark.status()
                self._json(200, state)
            elif mutating and path == "/api/bark/test" and app.bark is not None:
                self._body()
                try:
                    app.bark.test()
                except BarkError as exc:
                    raise APIError(502 if exc.retryable else 400, str(exc)) from None
                self._json(200, {"ok": True})
            elif path == "/api/watches":
                if mutating:
                    data = self._body()
                    self._json(201, app.add(data.get("url", ""), data.get("permission_confirmed") is True))
                else:
                    self._json(200, {"watches": app.directory()})
            elif mutating and path == "/api/watches/enable":
                data = self._body()
                self._json(200, app.enable(data.get("ids"), data.get("permission_confirmed") is True))
            elif mutating and path == "/api/demo":
                self._body()
                self._json(201, app.demo())
            elif match := WATCH.fullmatch(path):
                id, action, version = match.groups()
                target = int(id)
                if mutating and action == "read":
                    through = self._body().get("through_version")
                    if type(through) is not int or not 0 <= through < 10**18:
                        raise APIError(400, "已读版本号无效。")
                    value = app.store.mark_read(target, through)
                elif mutating and action == "check":
                    self._body()
                    value = app.check(target)
                elif mutating and action == "rename":
                    label = self._body().get("display_name")
                    if not isinstance(label, str) or len(label.strip()) > 60 or any(ord(ch) < 32 for ch in label.strip()):
                        raise APIError(400, "简称最多 60 个字符，不能为空白行或包含控制字符。")
                    value = app.store.rename(target, label.strip())
                elif not mutating and version:
                    value = app.store.version(target, int(version))
                elif not mutating and not action:
                    value = app.store.detail(target)
                else:
                    raise APIError(405, "此路径不支持该请求方法。")
                self._json(200, self._found(value))
            else:
                raise APIError(404, "页面不存在。")
        except APIError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:
            LOG.exception("Handling request failed")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "本地服务异常，请查看终端日志。"})

    do_GET = _dispatch
    do_HEAD = _dispatch
    do_POST = _dispatch


def contest_groups() -> dict[str, str]:
    """Use the catalog's original group names, independent of editable display labels."""
    try:
        entries = json.loads(CONTEST_CATALOG.read_text(encoding="utf-8-sig"))["entries"]
        grouped: dict[str, dict[str, str]] = {}
        for row in entries:
            suffix = {"rules": "细则", "questions": "提问"}.get(row["category"])
            label = row["display_name"]
            if suffix and label.endswith(suffix) and len(label) > len(suffix):
                grouped.setdefault(label[:-len(suffix)], {})[row["category"]] = canonical_url(row["url"])
        return {url: group for group, parts in grouped.items() if len(parts) == 2 for url in parts.values()}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def import_catalog(store: Store, path: Path) -> dict:
    packet = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = packet.get("entries") if isinstance(packet, dict) else None
    if not isinstance(entries, list) or not 0 < len(entries) <= 500:
        raise ValueError("导入清单应包含 1–500 条 entries。")
    cleaned = []
    seen = set()
    for i, row in enumerate(entries, 1):
        if not isinstance(row, dict):
            raise ValueError(f"第 {i} 条应为对象。")
        url = canonical_url(row.get("url"))
        if url in seen:
            raise ValueError(f"第 {i} 条为重复网址：{url}")
        seen.add(url)
        display_name = row.get("display_name", "")
        category = row.get("category", "")
        title = row.get("title", "")
        priority = row.get("priority", 0)
        if (not isinstance(display_name, str) or not 0 < len(display_name.strip()) <= 60
                or any(ord(ch) < 32 for ch in display_name.strip())
                or not isinstance(title, str) or len(title) > 300
                or not isinstance(category, str) or len(category) > 40
                or type(priority) is not int or not 0 <= priority <= 100):
            raise ValueError(f"第 {i} 条的简称、标题、分类或优先级无效。")
        cleaned.append({"url": url, "title": title.strip(), "display_name": display_name.strip(), "category": category.strip(),
                        "priority": priority, "archive_enabled": True, "archive_basis": "license"})
    previous = {watch["url"] for watch in store.list()}
    result = store.upsert_catalog(cleaned)
    return {"input": str(path.resolve()), "items": len(result), "new": sum(w["url"] not in previous for w in result),
            "updated": sum(w["url"] in previous for w in result), "labels": [w["display_name"] for w in result]}


def main() -> None:
    p = argparse.ArgumentParser(description="启动 info-hub 本地 CSDN 网页追踪服务")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--db", type=Path, default=ROOT / "runs" / "web-watch" / "watch.sqlite3")
    p.add_argument("--interval-minutes", type=int, default=30, help="北京时间 08:00–22:00 内的定时检查间隔，默认 30 分钟")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--import-catalog", type=Path, help="导入 JSON 目录后退出；正文仅在源站声明开放许可时保存")
    opts = p.parse_args()
    if not 0 <= opts.port <= 65535 or not 15 <= opts.interval_minutes <= 43200:
        p.error("端口 0–65535；检查周期 15–43200 分钟。")
    if opts.import_catalog:
        try:
            print(json.dumps(import_catalog(Store(opts.db), opts.import_catalog), ensure_ascii=False))
        except (OSError, ValueError) as exc:
            p.error(str(exc))
        return
    if not PAGE.is_file():
        p.error(f"未找到 HTML 页面：{PAGE}")
    logging.basicConfig(level=logging.DEBUG if opts.debug else logging.INFO)
    collector = Collector()
    store = Store(opts.db)
    schedule = CheckSchedule(opts.interval_minutes)
    app = Watcher(store, collector, opts.interval_minutes * 60, schedule=schedule)
    worker = threading.Thread(target=app.loop, name="info-hub-watch", daemon=True)
    bark_worker = None
    bark = None
    try:
        with LocalServer(opts.port, app) as server:
            bark = Delivery(Settings(opts.db.with_suffix(".bark.json")), Outbox(opts.db), BarkClient())
            app.bark = bark
            bark.outbox.recover_round()
            bark_worker = threading.Thread(target=bark.loop, args=(app.stop,), name="info-hub-watch-bark", daemon=True)
            bark_worker.start()
            worker.start()
            print(f"Info-hub Watch: http://127.0.0.1:{server.server_port}/watch/csdn", flush=True)
            start, end = schedule.minute_window()
            print(f"SQLite: {opts.db.resolve()} | check: every {opts.interval_minutes} min, {start}-{end} Beijing | Ctrl+C to stop", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop.set()
        app.wake.set()
        if bark:
            bark.notify()
        if worker.is_alive():
            worker.join(timeout=15)
        app.wait_for_manual_sweep(timeout=15)
        if bark_worker is not None and bark_worker.is_alive():
            bark_worker.join(timeout=12)
        if bark:
            bark.close()
        collector.close()


if __name__ == "__main__":
    main()

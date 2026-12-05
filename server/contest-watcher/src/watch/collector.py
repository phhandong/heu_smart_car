from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from src.core.compliance import RateLimiter
from src.core.contracts import Item


HOST = "blog.csdn.net"
ZHUOQING_HOST = "zhuoqing.blog.csdn.net"
ZHUOQING_AUTHOR = "zhuoqingjoking97298"
AGENT = "info-hub-watch"
PATH = re.compile(r"/[A-Za-z0-9_.-]+/article/details/([0-9]{1,24})/?\Z")
ALIAS_PATH = re.compile(r"/article/details/([0-9]{1,24})/?\Z")
MAX_BODY = 4 * 1024 * 1024
BLOCKS = frozenset("p div section figure figcaption blockquote li dt dd h1 h2 h3 h4 h5 h6 tr".split())
NOISE = (
    "script, style, noscript, iframe, button, .recommend-box, .recommend-item-box, "
    ".article-bar-top, .article-bar-bottom, .toolbar-advert, .ad, .pre-numbering, "
    ".line-numbers-rows, .hljs-button, [hidden], [aria-hidden='true']"
)
GATE = "#article_content .hide-article-box, #article_content .article-show-more, #article_content .pay-box, #article_content .vip-read-box"
HTML_TAGS = frozenset((
    "a abbr b blockquote br caption center cite code col colgroup dd del div dl dt em figcaption figure font "
    "h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q s samp section small span strong sub sup table "
    "tbody td tfoot th thead tr u ul var"
).split())
VOID_TAGS = frozenset("br col hr img".split())
DROP_TAGS = frozenset((
    "applet audio base button canvas embed foreignobject form frame frameset iframe input link math meta noscript "
    "object option script select source style svg template textarea track video"
).split())
ALIGN_TAGS = frozenset("caption center div h1 h2 h3 h4 h5 h6 img p table td th tr".split())
INLINE_ALIGNMENT = re.compile(r"(?:^|;)\s*text-align\s*:\s*(left|right|center|justify)\s*(?:!important\s*)?(?:;|$)", re.I)
CODE_CLASS = re.compile(r"(?:language-[a-z0-9_+.-]{1,30}|hljs(?:-[a-z0-9_-]{1,30})?)\Z", re.I)
HTML_COLOR = re.compile(r"(?:#[0-9a-f]{3}|#[0-9a-f]{6}|[a-z]{1,24})\Z", re.I)
FONT_FACE = re.compile(r"[\w ,-]{1,80}\Z")


class CheckError(ValueError):
    def __init__(self, message: str, outcome: str = "error"):
        super().__init__(message)
        self.outcome = outcome


def canonical_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("请输入完整的 CSDN 博文链接。")
    parsed = urlsplit(url.strip())
    if parsed.scheme == "https" and parsed.netloc.lower() == ZHUOQING_HOST:
        match = ALIAS_PATH.fullmatch(parsed.path)
        if match:
            return f"https://{HOST}/{ZHUOQING_AUTHOR}/article/details/{match[1]}"
    if parsed.scheme != "https" or parsed.netloc.lower() != HOST or not PATH.fullmatch(parsed.path):
        raise ValueError("首版仅支持 https://blog.csdn.net/作者/article/details/文章ID 格式的博文。")
    if parsed.path.split("/")[1] in {".", ".."}:
        raise ValueError("CSDN 博文链接无效。")
    return f"https://{HOST}{parsed.path.rstrip('/')}"


def _body_text(root: Tag) -> str:
    lines: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        line = re.sub(r"\s+", " ", "".join(pending)).strip()
        if line:
            lines.append(line)
        pending.clear()

    def visit(node: Tag | NavigableString) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            pending.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        if node.name == "pre":
            flush()
            for br in node.find_all("br"):
                br.replace_with("\n")
            code = node.get_text().replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            if code:
                fence = "`" * max(3, 1 + max((len(s) for s in re.findall(r"`+", code)), default=0))
                lines.extend((fence, code, fence))
            return
        if node.name in BLOCKS or node.name == "br":
            flush()
        if node.name == "td" and pending:
            pending.append(" | ")
        for child in node.children:
            visit(child)
        if node.name in BLOCKS:
            flush()

    visit(root)
    flush()
    return "\n".join(lines)


def _has_open_license(soup: BeautifulSoup) -> bool:
    for link in soup.select(".href-article-edit-new a[href], .simple-article-license__detail a[href], "
                            ".article-copyright a[href], .copyright-box a[href]"):
        parsed = urlsplit(link["href"])
        if (parsed.scheme in {"http", "https"} and parsed.netloc.lower() == "creativecommons.org"
                and parsed.path.rstrip("/") == "/licenses/by-sa/4.0"
                and not link.find_parent(id="article_content")):
            return True
    return False


def _source_updated_at(soup: BeautifulSoup) -> str:
    for meta in soup.select('meta[property="article:modified_time"], meta[name="article:modified_time"], '
                            'meta[property="og:updated_time"], meta[name="og:updated_time"]'):
        value = str(meta.get("content", "")).strip()
        if not 10 <= len(value) <= 42:
            continue
        try:
            timestamp = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        except ValueError:
            continue
        if timestamp.utcoffset() is not None and 2000 <= timestamp.year <= 2100:
            return timestamp.isoformat(timespec="seconds")
    return ""


def _public_url(value: object, base: str, *, image: bool = False) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 4096:
        return ""
    value = value.strip()
    if not value or "\\" in value or any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        return ""
    try:
        resolved = urljoin(base, value)
        parsed = urlsplit(resolved)
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower()
        port = parsed.port
    except (ValueError, UnicodeError):
        return ""
    if not host or parsed.scheme not in {"http", "https"} or parsed.username is not None or parsed.password is not None:
        return ""
    expected_port = 443 if parsed.scheme == "https" else 80
    if port not in {None, expected_port}:
        return ""
    if image:
        return resolved if parsed.scheme == "https" and (host == "csdnimg.cn" or host.endswith(".csdnimg.cn")) else ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.rstrip(".").split(".")
        if (len(labels) < 2 or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", labels[-1])
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
                or labels[-1] in {"localhost", "local", "internal", "test"}):
            return ""
    else:
        if not address.is_global:
            return ""
    return resolved


def _bounded_integer(value: object, *, low: int, high: int) -> str:
    value = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,5}", value):
        return ""
    number = int(value)
    return str(number) if low <= number <= high else ""


def _dimension(value: object, *, allow_percent: bool = False) -> str:
    value = str(value).strip().lower()
    if allow_percent and value.endswith("%"):
        amount = _bounded_integer(value[:-1], low=1, high=100)
        return f"{amount}%" if amount else ""
    return _bounded_integer(value.removesuffix("px"), low=1, high=1600)


def _body_html(root: Tag, source: str) -> str:
    """Render only inert, audited article markup; never persist upstream HTML verbatim."""
    chunks: list[str] = []

    def emit(node: Tag | NavigableString, depth: int = 0) -> None:
        if depth > 100 or isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            chunks.append(escape(str(node), quote=False))
            return
        if not isinstance(node, Tag):
            return
        tag = node.name.lower()
        if tag in DROP_TAGS:
            if tag == "svg" and "flowchart" in node.get("class", ()):
                chunks.append('<p class="article-diagram-note">流程图请查看<a href="' + escape(source, quote=True)
                              + '" target="_blank" rel="noopener noreferrer">原网页</a>。</p>')
            return
        attrs: dict[str, str] = {}
        if tag == "a":
            href = _public_url(node.get("href"), source)
            if href:
                attrs.update(href=href, target="_blank", rel="noopener noreferrer")
            else:
                tag = "span"
        if tag == "img":
            src = next((url for key in ("data-src", "data-original", "data-lazy-src", "src")
                        if (url := _public_url(node.get(key), source, image=True))), "")
            if not src:
                return
            attrs.update(src=src, alt=str(node.get("alt", ""))[:300],
                         loading="lazy", decoding="async", referrerpolicy="no-referrer")
        if tag in ALIGN_TAGS:
            align = str(node.get("align", "")).lower().strip()
            if align not in {"left", "right", "center", "justify"}:
                inline = INLINE_ALIGNMENT.search(str(node.get("style", "")))
                align = inline[1].lower() if inline else ""
            if align:
                attrs["align"] = align
        if tag in {"img", "table", "td", "th", "col"}:
            width = _dimension(node.get("width", ""), allow_percent=True)
            if width:
                attrs["width"] = width
        if tag == "img":
            height = _dimension(node.get("height", ""))
            if height:
                attrs["height"] = height
        if tag in {"td", "th", "col", "colgroup"}:
            fields = ("colspan", "rowspan") if tag in {"td", "th"} else ("span",)
            for field in fields:
                value = _bounded_integer(node.get(field, ""), low=1, high=100)
                if value:
                    attrs[field] = value
            scope = str(node.get("scope", "")).lower()
            if tag == "th" and scope in {"row", "col", "rowgroup", "colgroup"}:
                attrs["scope"] = scope
        if tag in {"ol", "li"}:
            field = "start" if tag == "ol" else "value"
            value = _bounded_integer(node.get(field, ""), low=-10000, high=10000)
            if value:
                attrs[field] = value
        if tag == "font":
            color, size, face = (str(node.get(key, "")).strip() for key in ("color", "size", "face"))
            if HTML_COLOR.fullmatch(color):
                attrs["color"] = color
            if re.fullmatch(r"[+-]?[1-7]", size):
                attrs["size"] = size
            if FONT_FACE.fullmatch(face):
                attrs["face"] = face
        if tag in {"pre", "code", "span"}:
            tokens = [value for value in node.get("class", ()) if CODE_CLASS.fullmatch(value)]
            if tokens:
                attrs["class"] = " ".join(tokens[:6])
        if tag in {"a", "abbr", "img"} and node.get("title"):
            attrs["title"] = str(node["title"])[:300]
        allowed = tag in HTML_TAGS
        if allowed:
            attributes = "".join(f' {key}="{escape(value, quote=True)}"' for key, value in attrs.items())
            chunks.append(f"<{tag}{attributes}>")
            if tag in VOID_TAGS:
                return
        for child in node.children:
            emit(child, depth + 1)
        if allowed:
            chunks.append(f"</{tag}>")

    for child in root.children:
        emit(child)
    result = "".join(chunks).strip()
    return result if len(result.encode("utf-8")) <= MAX_BODY else ""


def extract_article(html: str, url: str, *, require_open_license: bool = False) -> Item:
    url = canonical_url(url)
    soup = BeautifulSoup(html, "html.parser")
    vip = soup.select_one('meta[name="viparticle"]')
    if vip and str(vip.get("content", "")).strip().lower() in {"true", "1", "yes"}:
        raise CheckError("该文章标记为付费或仅会员可见，未保存正文。", "blocked")
    if soup.select_one(GATE):
        raise CheckError("页面显示正文阅读限制，未保存可能不完整的正文。", "blocked")
    heading = soup.select_one("h1#articleContentId")
    body = soup.select_one("#article_content #content_views")
    if not heading or not body:
        raise CheckError("未识别到标准 CSDN 标题或正文，未覆盖上次有效快照。")
    if require_open_license and not _has_open_license(soup):
        raise CheckError("未识别到原文的 CC BY-SA 4.0 许可声明；没有保存正文。", "authorization_pending")
    # A matched wrapper may contain other matched nodes; remove children first.
    for unwanted in reversed(body.select(NOISE)):
        unwanted.decompose()
    title = " ".join(heading.get_text().split())
    article_html = _body_html(body, url)
    content = _body_text(body)
    if not title or not content:
        raise CheckError("标题或正文为空，未覆盖上次有效快照。")
    article_id = url.rsplit("/", 1)[-1]
    return Item(platform="csdn", kind="article", id=article_id, url=url, title=title, content=content,
                raw={"article_html": article_html, "source_updated_at": _source_updated_at(soup)}).stamp("csdn_watch")


def _allowed(rules: str, path: str) -> bool:
    """Evaluate matching robots groups, length precedence, wildcards and `$`."""
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    patterns: list[tuple[str, str]] = []
    for line in rules.lstrip("\ufeff").splitlines():
        field, _, value = line.split("#", 1)[0].partition(":")
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent" and value:
            if patterns:
                groups.append((agents, patterns))
                agents, patterns = [], []
            agents.append(value.lower())
        elif field in {"allow", "disallow"} and agents:
            patterns.append((field, value))
    if agents:
        groups.append((agents, patterns))
    specific = [patterns for agents, patterns in groups if AGENT in agents]
    chosen = specific or [patterns for agents, patterns in groups if "*" in agents]
    matches: list[tuple[int, bool]] = []
    for group in chosen:
        for field, rule in group:
            if not rule.startswith("/"):
                continue
            exact = rule.endswith("$")
            prefix = rule[:-1] if exact else rule
            regex = ".*".join(re.escape(part) for part in prefix.split("*"))
            if re.match(regex + (r"\Z" if exact else ""), path):
                matches.append((len(prefix.replace("*", "")), field == "allow"))
    return max(matches, default=(0, True))[1]


@dataclass(frozen=True)
class Observation:
    outcome: str
    item: Item | None = None
    error: str = ""
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    transient_network: bool = False

    @property
    def retryable(self) -> bool:
        return self.outcome == "error" and (self.http_status in RETRYABLE_HTTP or self.transient_network)


REQUEST_INTERVAL_SECONDS = 8.0
RETRYABLE_HTTP = frozenset({500, 502, 503, 504, 520, 521, 522, 523, 524})


class Collector:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._client = httpx.Client(transport=transport, follow_redirects=False, timeout=12, trust_env=False,
                                    headers={"User-Agent": AGENT, "Accept": "text/html,text/plain;q=.9"})
        self._rate = RateLimiter(REQUEST_INTERVAL_SECONDS)
        self._rules: tuple[float, str] | None = None
        self._retry_at = 0.0

    def close(self) -> None:
        self._client.close()

    def in_backoff(self) -> bool:
        return time.monotonic() < self._retry_at

    @staticmethod
    def _read(response: httpx.Response, max_bytes: int) -> str:
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            raw.extend(chunk)
            if len(raw) > max_bytes:
                raise CheckError("响应超出大小上限，未保存不完整的正文。")
        return raw.decode(response.encoding or "utf-8", errors="strict")

    def _robots(self, path: str) -> None:
        if self._rules is None or time.monotonic() >= self._rules[0]:
            self._rate.wait(HOST)
            with self._client.stream("GET", f"https://{HOST}/robots.txt") as response:
                if response.status_code == 429:
                    self._backoff(response.headers.get("Retry-After"))
                if response.status_code != 200:
                    raise CheckError(f"暂不能确认 robots.txt（HTTP {response.status_code}），本次不访问正文。")
                rules = self._read(response, 256 * 1024)
            if not re.search(r"^\s*user-agent\s*:", rules, re.I | re.M):
                raise CheckError("robots.txt 无法识别，本次不访问正文。")
            self._rules = time.monotonic() + 6 * 3600, rules
        if not _allowed(self._rules[1], path):
            raise CheckError("robots.txt 不允许检查这个路径。", "blocked")

    def _backoff(self, retry_after: str | None) -> None:
        seconds = 15 * 60.0
        if retry_after:
            try:
                seconds = float(int(retry_after))
            except (TypeError, ValueError, OverflowError):
                try:
                    when = parsedate_to_datetime(retry_after)
                    seconds = ((when if when.tzinfo else when.replace(tzinfo=timezone.utc)) - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    pass
        self._retry_at = time.monotonic() + max(5.0, seconds)

    def check(self, url: str, *, etag: str | None = None, last_modified: str | None = None,
              require_open_license: bool = False) -> Observation:
        status: int | None = None
        try:
            url = canonical_url(url)
            if self.in_backoff():
                return Observation("error", error="站点限流，正在等待 Retry-After。")
            self._robots(urlsplit(url).path)
            self._rate.wait(HOST)
            headers = {}
            if etag:
                headers["If-None-Match"] = etag
            if last_modified:
                headers["If-Modified-Since"] = last_modified
            with self._client.stream("GET", url, headers=headers) as response:
                status = response.status_code
                if status == 304:
                    return Observation("unchanged", http_status=status)
                if status in {404, 410}:
                    return Observation("missing", error=f"原文返回 HTTP {status}", http_status=status)
                if status in {401, 403}:
                    return Observation("blocked", error=f"源站拒绝访问（HTTP {status}）", http_status=status)
                if status == 429:
                    self._backoff(response.headers.get("Retry-After"))
                    return Observation("error", error="源站限流，已暂停发请求等待 Retry-After。", http_status=status)
                if status != 200:
                    if status in RETRYABLE_HTTP and response.headers.get("Retry-After"):
                        self._backoff(response.headers["Retry-After"])
                    suffix = "（不自动跟随跳转）" if 300 <= status < 400 else ""
                    return Observation("error", error=f"原文返回 HTTP {status}{suffix}", http_status=status)
                if "text/html" not in response.headers.get("Content-Type", "").lower():
                    raise CheckError("返回的不是 HTML 页面。")
                item = extract_article(self._read(response, MAX_BODY), url, require_open_license=require_open_license)
                return Observation("ok", item, http_status=status, etag=response.headers.get("ETag"),
                                   last_modified=response.headers.get("Last-Modified"))
        except CheckError as exc:
            return Observation(exc.outcome, error=str(exc), http_status=status)
        except (ValueError, httpx.HTTPError) as exc:
            return Observation("error", error=f"检查失败：{type(exc).__name__}", http_status=status,
                               transient_network=isinstance(exc, (httpx.TimeoutException, httpx.NetworkError,
                                                                   httpx.RemoteProtocolError)))

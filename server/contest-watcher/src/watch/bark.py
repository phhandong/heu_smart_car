"""Send local watch changes to the official Bark relay without exposing its device key."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx


HOST = "api.day.app"
PUSH_URL = f"https://{HOST}/push"
KEY = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")


class BarkError(Exception):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def parse_device_key(url: str) -> str:
    if isinstance(url, str) and len(url) <= 4096:
        try:
            parsed = urlsplit(url.strip())
            key = parsed.path.partition("/")[2].partition("/")[0]
            if parsed.scheme == "https" and parsed.netloc.lower() == HOST and KEY.fullmatch(key):
                return key
        except ValueError:
            pass
    raise BarkError("请输入 Bark App 提供的 https://api.day.app/ 推送地址（不是命令）。")


def _dpapi(value: bytes, *, decrypt: bool = False) -> bytes:
    """The Windows account that saved a key is the only one that can read it."""
    import ctypes as c
    from ctypes import wintypes as w

    class Blob(c.Structure):
        _fields_ = [("size", w.DWORD), ("pointer", c.POINTER(c.c_ubyte))]

    crypt = c.WinDLL("crypt32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                          c.c_void_p, w.DWORD, c.POINTER(Blob)]
    operation.restype = w.BOOL
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    source_buffer = (c.c_ubyte * len(value)).from_buffer_copy(value)
    source, output = Blob(len(value), source_buffer), Blob()
    if not operation(c.byref(source), None, None, None, None, 1, c.byref(output)):
        raise BarkError("Windows 无法读取或保存 Bark 密钥。请用原 Windows 账号，或重新填写地址。")
    try:
        return c.string_at(output.pointer, output.size)
    finally:
        kernel.LocalFree(output.pointer)


@dataclass(frozen=True)
class BarkSettings:
    enabled: bool = False
    key: str = field(default="", repr=False)


class Settings:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> BarkSettings:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return BarkSettings()
        except (OSError, ValueError):
            raise BarkError("无法读取 Bark 配置，请重新填写地址。") from None
        try:
            enabled, protected = payload["enabled"], payload["device"]
            if type(enabled) is not bool or not isinstance(protected, str):
                raise ValueError
            if not protected and not enabled:
                return BarkSettings()
            prefix, value = protected.split(":", 1)
            if prefix == "dpapi" and os.name == "nt":
                key = _dpapi(base64.b64decode(value, validate=True), decrypt=True).decode("ascii")
            elif prefix == "local" and os.name != "nt":
                key = value
            else:
                raise ValueError
            if not KEY.fullmatch(key):
                raise ValueError
            return BarkSettings(enabled, key)
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise BarkError("Bark 配置无效，请重新填写地址。") from None

    def save(self, settings: BarkSettings) -> None:
        if (settings.enabled and not settings.key) or (settings.key and not KEY.fullmatch(settings.key)):
            raise BarkError("请先填写有效的 Bark 推送地址。")
        protected = ""
        if settings.key:
            protected = ("dpapi:" + base64.b64encode(_dpapi(settings.key.encode("ascii"))).decode("ascii")
                         if os.name == "nt" else "local:" + settings.key)
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", delete=False,
                                             dir=self.path.parent, prefix=".bark-save-") as handle:
                temporary = handle.name
                json.dump({"enabled": settings.enabled, "device": protected}, handle)
                handle.write("\n")
            os.replace(temporary, self.path)
            temporary = None
        except OSError:
            raise BarkError("无法保存本地 Bark 配置。") from None
        finally:
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass


class BarkClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._client = httpx.Client(transport=transport, timeout=8, follow_redirects=False,
                                    trust_env=False, headers={"User-Agent": "info-hub-watch"})

    def close(self) -> None:
        self._client.close()

    def send(self, key: str, *, title: str, body: str, url: str | None = None) -> None:
        if not KEY.fullmatch(key):
            raise BarkError("Bark 密钥无效，请重新填写地址。")
        payload = {"device_key": key, "title": title, "body": body, "group": "info-hub 网页追踪"}
        if url:
            payload["url"] = url
        status = 0
        try:
            with self._client.stream("POST", PUSH_URL, json=payload) as response:
                status = response.status_code
                if status == 200:
                    data = bytearray()
                    for chunk in response.iter_bytes(chunk_size=8192):
                        data.extend(chunk)
                        if len(data) > 65536:
                            break
                    if len(data) <= 65536:
                        try:
                            result = json.loads(data)
                        except (ValueError, UnicodeError):
                            result = None
                        if isinstance(result, dict) and type(result.get("code")) is int:
                            status = result["code"]
                            if status == 200:
                                return
                        else:
                            raise BarkError("Bark 未返回可确认的结果。", retryable=True)
                    else:
                        raise BarkError("Bark 返回的结果过大，未确认发送。", retryable=True)
        except httpx.HTTPError:
            raise BarkError("暂时无法连接 Bark 服务。", retryable=True) from None
        if status in {400, 401, 403, 404, 410}:
            raise BarkError("Bark 拒绝了推送，请在 App 中确认推送地址并重新保存。")
        if status == 429:
            raise BarkError("Bark 服务限流，稍后可重试。", retryable=True)
        if 500 <= status < 600:
            raise BarkError("Bark 服务暂时不可用。", retryable=True)
        raise BarkError("Bark 未确认发送。")

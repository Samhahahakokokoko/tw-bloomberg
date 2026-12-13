"""資料來源規則：不自動抓證交所主站、即時報價站與公開資訊觀測站；缺真實資料就明說，不用估計或亂數頂替。

開放資料 openapi.twse.com.tw 不受影響。
"""
from __future__ import annotations

import contextvars
import os
from typing import Awaitable, NoReturn, TypeVar

import httpx

BLOCKED_HOSTS = frozenset({
    "twse.com.tw", "www.twse.com.tw", "wwwc.twse.com.tw", "mis.twse.com.tw",
    "mops.twse.com.tw", "mopsov.twse.com.tw", "mopsfin.twse.com.tw",
})
T = TypeVar("T")
_missing: contextvars.ContextVar[list | None] = contextvars.ContextVar("missing_data", default=None)


class NoRealData(Exception):
    """沒有真實資料可用。訊息可以直接給使用者看。"""


class SourceDisabled(httpx.RequestError):
    """這個網站不允許自動抓取，請求在送出前就擋下。"""


def _note(what: str) -> None:
    seen = _missing.get()
    if seen is not None:
        seen.append(what)


def no_data(what: str) -> NoReturn:
    """取代原本的亂數／示範資料。"""
    _note(what)
    raise NoRealData(f"{what}目前沒有可用的真實資料，不顯示估計值")


async def real_only(job: Awaitable[T], what: str) -> T:
    """執行 job；過程中只要有一項資料缺少，就整份不顯示（gather 會吞掉例外，所以另外記）。"""
    seen: list = []
    token = _missing.set(seen)
    try:
        result = await job
    except (NoRealData, SourceDisabled):
        result, seen = None, seen or [what]
    finally:
        _missing.reset(token)
    if seen:
        no_data(what)
    return result


async def some_real(job: Awaitable[dict], what: str, rows: str) -> dict:
    """報告本來就會略過抓不到的項目：只要還有真實的項目就顯示，一項都沒有才說沒資料。"""
    result = await job
    if not result[rows]:
        no_data(what)
    return result


def check(host: str, request: httpx.Request | None = None) -> None:
    host = (host or "").lower().rstrip(".")
    if host in BLOCKED_HOSTS:
        _note(host)
        raise SourceDisabled(f"{host} 不自動抓取", request=request)


def install() -> None:
    """在傳輸層擋，轉址後的網址也會被擋。重複呼叫沒有副作用。"""
    if getattr(httpx, "_source_policy", False):
        return
    httpx._source_policy = True
    a_send, s_send = httpx.AsyncHTTPTransport.handle_async_request, httpx.HTTPTransport.handle_request

    async def a(self, request):
        check(request.url.host, request)
        return await a_send(self, request)

    def s(self, request):
        check(request.url.host, request)
        return s_send(self, request)

    httpx.AsyncHTTPTransport.handle_async_request, httpx.HTTPTransport.handle_request = a, s

    try:
        from urllib.parse import urlsplit
        from requests.adapters import HTTPAdapter
    except ImportError:
        return
    r_send = HTTPAdapter.send

    def r(self, request, *args, **kw):
        check(urlsplit(request.url).hostname or "")
        return r_send(self, request, *args, **kw)

    HTTPAdapter.send = r


if os.getenv("SOURCE_POLICY", "on") != "off":      # off 只給測試用
    install()

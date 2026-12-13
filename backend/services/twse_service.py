"""TWSE OpenAPI 串接服務 — 即時報價、K線、三大法人"""
import asyncio
import httpx
from datetime import datetime, timedelta
import time
from typing import Optional
from loguru import logger

from ..utils.retry import retry


TWSE_BASE = "https://openapi.twse.com.tw/v1"
TPEX_BASE = "https://www.tpex.org.tw/openapi/v1"

# 60-second in-memory cache for fetch_market_overview (called from 7+ places)
_overview_cache: dict = {}
_overview_cache_ts: float = 0.0
_OVERVIEW_TTL = 60.0


def _safe_float(v, default=0.0):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _first_level(raw: str) -> float:
    if not raw:
        return 0.0
    return _safe_float(str(raw).split("_")[0])


def _twse_date_to_iso(raw: str) -> str:
    value = str(raw or "").strip()
    if len(value) == 8 and value.isdigit() and value.startswith("20"):
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    if len(value) == 7 and value.isdigit():
        year = int(value[:3]) + 1911
        return f"{year:04d}-{value[3:5]}-{value[5:]}"
    return value


def _is_today_yyyymmdd(raw: str) -> bool:
    value = str(raw or "").strip()
    today = datetime.now()
    if value == today.strftime("%Y%m%d"):
        return True
    # ROC year format (YYYMMDD, 7 digits): e.g. 1140528
    roc_today = f"{today.year - 1911:03d}{today.strftime('%m%d')}"
    return value == roc_today


async def fetch_twse_quote(stock_code: str) -> dict:
    """Fetch latest TWSE daily close quote."""
    return await _fetch_twse_daily_quote(stock_code)


async def fetch_realtime_quote(stock_code: str) -> dict:
    """最近一次官方收盤。即時報價站不允許自動抓取，所以沒有盤中價。"""
    tasks = [asyncio.create_task(f(stock_code)) for f in (_fetch_twse_daily_quote, _fetch_tpex_daily_quote)]      # 上市、上櫃各查各的，一邊卡住不拖累另一邊
    _LOOKUPS.update(tasks)
    for t in tasks:
        t.add_done_callback(_LOOKUPS.discard)
    for done in asyncio.as_completed(tasks):
        result = await done
        if (result.get("price") or 0) > 0:      # 當天沒成交時收盤價是 "--"，不能當成 0 元
            return result
    return {}


_LOOKUPS: set = set()        # 先回答的那邊用完就走，另一邊留著把快取填好
_rows_cache: dict = {}       # 市場 → (到期時間, 資料)
_rows_lock: dict = {}


async def _daily_rows(market: str) -> list:
    """官方收盤表：五分鐘內共用一份；抓不到就一分鐘後再試，不拿舊的充數。"""
    key = (market, asyncio.get_running_loop())
    if key not in _rows_lock:
        for k in [k for k in _rows_lock if k[1].is_closed()]:
            del _rows_lock[k]
        _rows_lock[key] = asyncio.Lock()
    async with _rows_lock[key]:
        until, rows = _rows_cache.get(market, (0, []))
        if time.monotonic() >= until:
            try:
                rows = await (_raw_twse_daily_all if market == "twse" else _raw_tpex_daily_all)()
            except Exception as e:
                logger.error(f"[quote] {market}: {type(e).__name__}: {e}")
                rows = []
            from .report_screener import _iso_day, is_today
            today = any(is_today(_iso_day(r.get("Date"))) for r in rows[:5])
            _rows_cache[market] = (time.monotonic() + (300 if today else 30 if rows else 60), rows)      # 還是前一天的表：半分鐘後就再看一次，今天的收盤一公布就換上
        return rows


_TRIGGER_SLOTS = asyncio.Semaphore(8)


# ── 重試包裝的 raw HTTP helpers ────────────────────────────────────────────────

@retry(max_attempts=3, delay=2.0)
async def _raw_twse_daily_all() -> list:
    """TWSE STOCK_DAY_ALL — raises on error, retried by decorator"""
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        resp = await client.get(
            f"{TWSE_BASE}/exchangeReport/STOCK_DAY_ALL",
            params={"_": str(int(time.time() * 1000))},
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
        )
        resp.raise_for_status()
        return resp.json()


@retry(max_attempts=3, delay=2.0)
async def _raw_tpex_daily_all() -> list:
    """TPEX 收盤報價 — raises on error, retried by decorator.
    使用獨立 client（max_keepalive=0）+ 較長 read timeout 修復 chunked read 問題。
    """
    _urls = [
        f"{TPEX_BASE}/tpex_mainboard_daily_close_quotes",
        "https://www.tpex.org.tw/openapi/v2/tpex_mainboard_daily_close_quotes",
    ]
    last_err: Exception = RuntimeError("TPEX: no URL tried")
    for url in _urls:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10, read=35, write=10, pool=5),
                limits=httpx.Limits(max_keepalive_connections=0, max_connections=5),
                follow_redirects=True,
            ) as client:
                resp = await client.get(
                    url,
                    params={"_": str(int(time.time() * 1000))},
                    headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            last_err = e
            logger.warning(f"TPEX _raw_tpex_daily_all {url.split('/')[-2]} failed: {e}")
    raise last_err


# ── 公開 / 半公開查詢函式（final-fallback try/except 保留）──────────────────────

async def _fetch_twse_daily_quote(stock_code: str) -> dict:
    try:
        for item in await _daily_rows("twse"):
            if item.get("Code") == stock_code:
                return _normalize_twse_quote(item)
    except Exception as e:
        logger.error(f"TWSE quote error for {stock_code}: {type(e).__name__}: {e}")
    return {}


async def fetch_trigger_quote(stock_code: str) -> dict:
    """警報用：只回傳「今天」真的有成交的價格（Yahoo，約延遲 20 分鐘）。沒有就回空的，不拿昨天的收盤價觸發。"""
    from zoneinfo import ZoneInfo
    tpe = ZoneInfo("Asia/Taipei")
    async with _TRIGGER_SLOTS, httpx.AsyncClient(timeout=10, headers={"User-Agent": "Mozilla/5.0"}) as client:
        index = stock_code.startswith("^")      # 大盤指數沒有成交張數
        for suffix in ("",) if index else (".TW", ".TWO"):
            try:
                r = await client.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{stock_code}{suffix}", params={"interval": "1d", "range": "1d"})
                m = r.json()["chart"]["result"][0]["meta"]
                price, prev = float(m["regularMarketPrice"]), float(m.get("chartPreviousClose") or 0)
                at = datetime.fromtimestamp(int(m["regularMarketTime"]), tpe)
                volume = int(m.get("regularMarketVolume") or 0)
            except Exception as e:
                logger.debug(f"[trigger] {stock_code}{suffix}: {type(e).__name__}")
                continue
            if price <= 0 or (volume <= 0 and not index) or at.date() != datetime.now(tpe).date():
                continue
            return {"code": stock_code, "price": price, "close": price, "change": round(price - prev, 2) if prev else None,      # 不知道昨收就不給漲跌
                    "change_pct": round((price / prev - 1) * 100, 2) if prev else None, "volume": volume // 1000,
                    "source": "yahoo_delayed", "source_label": f"延遲報價 {at:%H:%M}", "is_realtime": False, "is_stale": False, "as_of": at.isoformat()}
    return {}


async def _fetch_tpex_daily_quote(stock_code: str) -> dict:
    try:
        for item in await _daily_rows("tpex"):
            if item.get("SecuritiesCompanyCode") == stock_code:
                return _normalize_tpex_quote(item)
    except Exception as e:
        logger.error(f"TPEX quote error for {stock_code}: {e}")
    return {}


async def fetch_kline(stock_code: str, date: Optional[str] = None) -> list[dict]:
    """
    歷史 K 線資料。

    資料來源優先順序：
      1. TradingView (tvDatafeed) — 最多 5000 根、日/週/月線、含技術面
      2. Yahoo Finance (yfinance)  — 6 個月、已還原除權息
    """
    # ── 1. TradingView (tvDatafeed) ──────────────────────────────────────────
    try:
        from .tvdatafeed_service import fetch_kline_tv
        records = await fetch_kline_tv(stock_code, interval="daily", n_bars=180)
        if records:
            return records
        logger.warning(f"[kline] tvdatafeed 無資料 ({stock_code})，嘗試 yfinance")
    except Exception as e:
        logger.warning(f"[kline] tvdatafeed 失敗 ({stock_code}): {e}，嘗試 yfinance")

    # ── 2. Yahoo Finance (yfinance) ───────────────────────────────────────────
    try:
        from .yfinance_service import fetch_kline_yf
        records = await fetch_kline_yf(stock_code, months=6)
        if records:
            return records
        logger.warning(f"[kline] yfinance 無資料 ({stock_code})，改用 TWSE API")
    except Exception as e:
        logger.warning(f"[kline] yfinance 失敗 ({stock_code}): {e}，改用 TWSE API")

    return []          # 證交所主站不自動抓取，沒有第三個來源


async def fetch_institutional(stock_code: str) -> dict:
    """三大法人買賣超 — T86 per-stock（OpenAPI 已 302，改用 chip_service）"""
    try:
        from .chip_service import fetch_chip_history
        chips = await fetch_chip_history(stock_code, days=5)
        if chips:
            latest = chips[-1]
            f = latest.get("foreign_net", 0)
            t = latest.get("trust_net", 0)
            d = latest.get("dealer_net", 0)
            return {
                "code": stock_code,
                "foreign_net": f,
                "investment_trust_net": t,
                "dealer_net": d,
                "total_net": f + t + d,
                "date": latest.get("date", ""),
            }
    except Exception as e:
        logger.error(f"fetch_institutional chip_service error {stock_code}: {e}")
    return {}


async def fetch_market_overview() -> dict:
    """大盤指數概況（60s TTL cache，避免多處同時呼叫 MI_INDEX）"""
    global _overview_cache, _overview_cache_ts
    if _overview_cache and (time.time() - _overview_cache_ts) < _OVERVIEW_TTL:
        return _overview_cache

    url = f"{TWSE_BASE}/exchangeReport/MI_INDEX"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            taiex = next((x for x in data if x.get("指數") == "發行量加權股價指數"), None)
            if taiex:
                if any(_safe_float(taiex.get(k), None) is None for k in ("收盤指數", "漲跌點數", "漲跌百分比")):
                    raise ValueError("TAIEX row incomplete")      # 缺欄位就當沒有，不當成 0
                sign = 1 if taiex.get("漲跌", "+") == "+" else -1
                # Use abs() because the raw numeric fields sometimes embed their own sign,
                # causing sign-flip when multiplied by the 漲跌 indicator.
                change = sign * abs(float(str(taiex.get("漲跌點數", "0")).replace(",", "") or "0"))
                pct    = sign * abs(float(str(taiex.get("漲跌百分比", "0")).replace(",", "") or "0"))
                result = {
                    "index": "TAIEX",
                    "value": float(str(taiex.get("收盤指數", "0")).replace(",", "")),
                    "change": change,
                    "change_pct": pct,
                    "date": taiex.get("日期", ""),
                }
                _overview_cache = result
                _overview_cache_ts = time.time()
                return result
    except Exception as e:
        logger.error(f"Market overview error: {e}")
    return _overview_cache  # return stale data on error rather than empty dict


async def fetch_stock_list() -> list[dict]:
    """全部上市股票清單"""
    url = f"{TWSE_BASE}/exchangeReport/STOCK_DAY_ALL"
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return [
                {"code": x["Code"], "name": x["Name"], "market": "TWSE"}
                for x in resp.json()
                if x.get("Code", "").isdigit()
            ]
    except Exception as e:
        logger.error(f"Stock list error: {e}")
    return []


def pct_text(v, digits: int = 1) -> str:
    """漲跌幅的文字；None = 不知道。"""
    return "漲跌不明" if v is None else f"{v:+.{digits}f}%"


def lots(shares) -> dict:
    """成交股數 → 張；欄位不是數字就不給，不當成零成交。"""
    s = str(shares or "").replace(",", "").strip()
    return {"volume": int(s) // 1000} if s.isdigit() else {}


def _px(key: str, v) -> dict:
    """開高低沒有數字就不給，不當成 0 元。"""
    p = _safe_float(v)
    return {key: p} if p else {}


def _change(price, change) -> dict:
    """漲跌欄位看不懂（--、空白、X）就不給，不當成平盤。"""
    try:
        c, p = float(str(change).replace(",", "").strip()), float(str(price).replace(",", "").strip())
    except ValueError:
        return {}
    return {"change": c, "change_pct": round(c / (p - c) * 100, 2)} if p > 0 and p != c else {}


def _normalize_twse_quote(item: dict) -> dict:
    date = item.get("Date", "")
    from .report_screener import is_today
    iso_date = _twse_date_to_iso(date)
    return {
        "code": item.get("Code", ""),
        "name": item.get("Name", ""),
        "price": _safe_float(item.get("ClosingPrice")),
        **_px("open", item.get("OpeningPrice")),
        **_px("high", item.get("HighestPrice")),
        **_px("low", item.get("LowestPrice")),
        **lots(item.get("TradeVolume")),
        **_change(item.get("ClosingPrice"), item.get("Change")),
        "date": date,
        "source": "twse_daily_close",
        "source_label": "TWSE 收盤",
        "is_realtime": False,
        "is_stale": not is_today(iso_date),
        "data_status": "daily_close",
        "as_of": iso_date,
        "timestamp": date,
    }


def _normalize_tpex_quote(item: dict) -> dict:
    date = item.get("Date", "")
    from .report_screener import is_today
    iso_date = _twse_date_to_iso(date)
    return {
        "code": item.get("SecuritiesCompanyCode", ""),
        "name": item.get("CompanyName", ""),
        "price": _safe_float(item.get("Close")),
        **_px("open", item.get("Open")),
        **_px("high", item.get("High")),
        **_px("low", item.get("Low")),
        **lots(item.get("TradingShares")),
        **_change(item.get("Close"), item.get("Change")),
        "date": date,
        "source": "tpex_daily_close",
        "source_label": "TPEx 收盤",
        "is_realtime": False,
        "is_stale": not is_today(iso_date),
        "data_status": "daily_close",
        "as_of": iso_date,
        "timestamp": date,
    }


def _normalize_kline(row: list) -> dict:
    def _to_float(val):
        try:
            return float(str(val).replace(",", ""))
        except Exception as e:
            return 0.0

    raw_date = row[0] if len(row) > 0 else ""
    # 民國年 "115/04/01" → "2026-04-01"
    try:
        parts = raw_date.split("/")
        if len(parts) == 3:
            western_year = int(parts[0]) + 1911
            raw_date = f"{western_year}-{parts[1]}-{parts[2]}"
    except Exception as e:
        pass

    return {
        "date": raw_date,
        "volume": _parse_int(str(row[1]).replace(",", "")) if len(row) > 1 else 0,
        "open": _to_float(row[3]) if len(row) > 3 else 0,
        "high": _to_float(row[4]) if len(row) > 4 else 0,
        "low": _to_float(row[5]) if len(row) > 5 else 0,
        "close": _to_float(row[6]) if len(row) > 6 else 0,
    }


def _parse_int(val) -> int:
    try:
        return int(str(val).replace(",", ""))
    except Exception as e:
        return 0


def _calc_change_pct(price, yesterday) -> float:
    try:
        p, y = float(price), float(yesterday)
        return round((p - y) / y * 100, 2) if y else 0.0
    except Exception as e:
        return 0.0


def _calc_pct(closing, change) -> float:
    try:
        c, ch = float(str(closing).replace(",", "")), float(str(change).replace(",", ""))
        prev = c - ch
        return round(ch / prev * 100, 2) if prev else 0.0
    except Exception as e:
        return 0.0

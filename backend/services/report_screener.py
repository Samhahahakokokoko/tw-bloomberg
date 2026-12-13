"""
report_screener.py — 多維度選股篩選器（v3 debug-fixed）

修復清單：
  [BUG-1] MASTER_POOL 靜態假資料 → enrich_with_realtime() 覆蓋真實收盤/量/法人
  [BUG-2] _build_rows 缺欄位 crash → safe_build_row() 防禦性建構
  [BUG-3] custom_screener regex 太窄 → 支援 天/日、全形數字、更多關鍵字
  [BUG-4] favorites_screener 未知代碼 → 嘗試 TWSE API，失敗才用安全預設
  [ADD]   unify_ticker_format() — 統一代碼格式
  [ADD]   validate_ticker_exists() — 驗證代碼有效性
  [ADD]   safe_lookup() — 安全查詢 MASTER_POOL
  [ADD]   ScreenerLogger — 記錄每次選股輸出，方便 debug 錯股
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field
import asyncio
from datetime import datetime
from enum import Enum
from ..utils.source_policy import NoRealData, no_data
from typing import Optional

import numpy as np

# ── Debug Logger ──────────────────────────────────────────────────────────────

_log = logging.getLogger("screener.debug")

# 若 root logger 無 handler，補一個 StreamHandler 確保能看到輸出
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )


class ScreenerLogger:
    """每次選股結果記錄 — 用來 debug 錯股、代碼錯誤"""

    @staticmethod
    def log_call(screen_type: str, sector: str, rows: list["StockRow"]) -> None:
        summary = {
            "ts":          datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "screen_type": screen_type,
            "sector":      sector,
            "total":       len(rows),
            "top5": [
                {
                    "rank":       r.day_rank,
                    "stock_id":   r.stock_id,
                    "name":       r.name,
                    "close":      r.close,
                    "change_pct": r.change_pct,
                    "model_score":r.model_score,
                    "data_source":getattr(r, "_data_source", "pool"),
                }
                for r in rows[:5]
            ],
        }
        _log.info("[ScreenerResult] %s", json.dumps(summary, ensure_ascii=False))

    @staticmethod
    def log_enrich(code: str, old_close: float, new_close: float, source: str) -> None:
        if abs(old_close - new_close) > 0.01:
            _log.info("[Enrich] %s close: %.1f → %.1f (source=%s)",
                      code, old_close, new_close, source)

    @staticmethod
    def log_unknown_ticker(code: str, reason: str) -> None:
        _log.warning("[UnknownTicker] code=%s reason=%s", code, reason)

    @staticmethod
    def log_regex_match(pattern: str, text: str, result) -> None:
        _log.debug("[Regex] pattern=%r text=%r result=%s", pattern, text, result)


# ── ScreenerType ──────────────────────────────────────────────────────────────

class ScreenerType(str, Enum):
    MOMENTUM  = "momentum"
    VALUE     = "value"
    CHIP      = "chip"
    BREAKOUT  = "breakout"
    AI        = "ai"
    SECTOR    = "sector"
    ALL       = "all"
    CUSTOM    = "custom"
    FAVORITES = "favorites"


# ── 代碼格式統一 & 驗證 ─────────────────────────────────────────────────────────

def unify_ticker_format(code: str) -> str:
    """
    [FIX-1] 統一股票代碼格式 → 純數字字串
    支援：
      "2330.TW" → "2330"
      "２３３０" → "2330"（全形）
      " 2330 "  → "2330"（空白）
      2330      → "2330"（int）
    """
    code = unicodedata.normalize("NFKC", str(code)).strip()
    for suffix in (".TW", ".TWO", ".tw", ".two", ".TWSE", ".TPEX"):
        if code.upper().endswith(suffix.upper()):
            code = code[: -len(suffix)]
    # 只保留數字與英文（台股代碼含字母如 00878B）
    code = re.sub(r"[^\w]", "", code).strip()
    return code


_valid_ticker_cache: set[str] = set()   # 從 API 回傳確認過的代碼


def validate_ticker_exists(code: str) -> bool:
    """[FIX-1] 驗證代碼有效性（先查 pool，再查 API cache，最後規則判斷）"""
    code = unify_ticker_format(code)
    if not code:
        return False
    if safe_lookup(code) is not None:
        return True
    if code in _valid_ticker_cache:
        return True
    # 台股代碼規則：4~6 碼，純數字或末位為英文（如 00878B）
    return bool(re.match(r"^\d{4,6}[A-Z]?$", code))


def safe_lookup(code: str) -> Optional[dict]:
    """[FIX-1] 安全查詢 MASTER_POOL，統一代碼格式後再比對"""
    code = unify_ticker_format(code)
    return next((d for d in _POOL_RAW if unify_ticker_format(d["stock_id"]) == code), None)


# ── StockRow ─────────────────────────────────────────────────────────────────

@dataclass
class StockRow:
    """選股表單列資料"""
    stock_id:       str
    name:           str
    sector:         str
    close:          float
    change_pct:     float
    volume:         float

    chip_5d:        float
    chip_20d:       float
    foreign_buy_days: int   = 0

    rev_yoy:        float = 0.0
    rev_mom:        float = 0.0
    eps_growth:     float = 0.0
    dividend_yield: float = 0.0
    pe_ratio:       float = 0.0
    eps_stability:  float = 0.0

    kd_weekly:      float = 50.0
    ma20_slope:     float = 0.0
    consec_up:      int   = 0
    vol_20d_max:    float = 0.0
    intraday_range: float = 0.0
    group_avg_change: float = 0.0
    breakout_pct:   float = 0.0
    target_price:   float = 0.0

    model_score:    float = 50.0
    confidence:     float = 50.0
    day_rank:       int   = 99

    momentum_score:     float = 50.0
    value_score:        float = 50.0
    chip_score_v:       float = 50.0
    tech_score:         float = 50.0
    fundamental_score:  float = 50.0

    tags: list[str] = field(default_factory=list)

    # ── 衍生欄位（由 safe_build_row 計算，供 movers_engine 等使用）──────────────
    vol_ratio:      float = 1.0    # volume / (vol_20d_max * 0.55)，近似量比
    ret_5d_approx:  float = 0.0    # change_pct*2 + slope 估算5日報酬（小數）
    foreign_net_5d: float = 0.0    # chip_5d 張數（三大法人5日淨買）

    # 內部追蹤欄位（不顯示在圖表）
    _data_source: str = field(default="pool", repr=False, compare=False)

    def volume_k(self) -> float:
        return self.volume / 1000

    def stars(self) -> str:
        n = round(max(0, min(5, self.model_score / 20)))
        return "★" * n + "☆" * (5 - n)


# ── 防禦性建構 StockRow ────────────────────────────────────────────────────────

# StockRow 所有欄位的安全預設值
_FIELD_DEFAULTS: dict = {
    "stock_id":          "????",
    "name":              "未知",
    "sector":            "其他",
    "close":             0.0,
    "change_pct":        0.0,
    "volume":            0.0,
    "chip_5d":           0.0,
    "chip_20d":          0.0,
    "foreign_buy_days":  0,
    "rev_yoy":           0.0,
    "rev_mom":           0.0,
    "eps_growth":        0.0,
    "dividend_yield":    0.0,
    "pe_ratio":          0.0,
    "eps_stability":     0.5,
    "kd_weekly":         50.0,
    "ma20_slope":        0.0,
    "consec_up":         0,
    "vol_20d_max":       0.0,
    "intraday_range":    0.0,
    "group_avg_change":  0.0,
    "breakout_pct":      0.0,
    "target_price":      0.0,
    "model_score":       50.0,
    "confidence":        50.0,
    "day_rank":          99,
    "momentum_score":    50.0,
    "value_score":       50.0,
    "chip_score_v":      50.0,
    "tech_score":        50.0,
    "fundamental_score": 50.0,
    # 衍生欄位預設
    "vol_ratio":         1.0,
    "ret_5d_approx":     0.0,
    "foreign_net_5d":    0.0,
}

_VALID_FIELDS = set(f.name for f in StockRow.__dataclass_fields__.values()
                    if not f.name.startswith("_"))


def safe_build_row(d: dict, rank: int = 99) -> StockRow:
    """
    [FIX-2] 防禦性建構 StockRow：
    - 統一代碼格式
    - 缺欄位補安全預設值
    - 型別錯誤強制轉換
    - 記錄 data_source
    """
    d = dict(d)
    # 統一代碼格式
    d["stock_id"] = unify_ticker_format(d.get("stock_id", ""))

    # 用預設值填補缺欄位
    for key, default in _FIELD_DEFAULTS.items():
        if key not in d or d[key] is None:
            d[key] = default

    # 型別強制轉換（避免 str 混入 float 欄位）
    float_fields = {k for k, v in _FIELD_DEFAULTS.items() if isinstance(v, float)}
    int_fields   = {k for k, v in _FIELD_DEFAULTS.items() if isinstance(v, int)}
    str_fields   = {k for k, v in _FIELD_DEFAULTS.items() if isinstance(v, str)}

    for key in float_fields:
        try:
            d[key] = float(str(d[key]).replace(",", "") or 0)
        except (TypeError, ValueError):
            d[key] = _FIELD_DEFAULTS[key]

    for key in int_fields:
        try:
            d[key] = int(float(str(d[key]).replace(",", "") or 0))
        except (TypeError, ValueError):
            d[key] = _FIELD_DEFAULTS[key]

    # ── 衍生欄位計算 ──────────────────────────────────────────────────────────
    # vol_ratio：今日成交量 vs 20日最大量，×1.8 換算為近似均量倍數
    # 台股實證：max ≈ avg × 1.8，所以 vol / (max / 1.8) = vol / max * 1.8
    _vol       = float(d.get("volume", 0) or 0)
    _vol_max   = float(d.get("vol_20d_max", 0) or 0)
    d["vol_ratio"] = (_vol / (_vol_max / 1.8)) if _vol_max > 100 else 1.0

    # ret_5d_approx：今日漲跌幅 × 2.0 + 均線斜率補正
    _chg_pct   = float(d.get("change_pct", 0) or 0) / 100   # % → 小數
    _slope     = float(d.get("ma20_slope", 0) or 0)
    _consec    = int(d.get("consec_up", 0) or 0)
    # 斜率 1.0 ≈ 均線每日漲 1%，5 日累積約 5% → slope × 0.005 ≈ 5日貢獻
    d["ret_5d_approx"] = _chg_pct * 2.0 + _slope * 0.005 + (_consec >= 4) * 0.01

    # foreign_net_5d：chip_5d 就是三大法人5日淨買張數
    d["foreign_net_5d"] = float(d.get("chip_5d", 0) or 0)

    # 只取 StockRow 認識的欄位
    kwargs = {k: v for k, v in d.items() if k in _VALID_FIELDS}
    kwargs["day_rank"] = rank

    try:
        row = StockRow(**kwargs)
    except Exception as e:
        _log.error("[safe_build_row] %s build failed: %s, using defaults", d.get("stock_id"), e)
        row = StockRow(
            stock_id=d.get("stock_id", "????"),
            name=d.get("name", "未知"),
            sector=d.get("sector", "其他"),
            close=float(d.get("close", 0)),
            change_pct=float(d.get("change_pct", 0)),
            volume=float(d.get("volume", 0)),
            chip_5d=float(d.get("chip_5d", 0)),
            chip_20d=float(d.get("chip_20d", 0)),
        )

    row._data_source = d.get("_data_source", "pool")
    return row


# ── 標籤計算 ─────────────────────────────────────────────────────────────────

LABEL_DEFS = {
    "week_core":  "★週核",
    "high_cons":  "☆高連",
    "new_money":  "•新資金",
    "same_group": "▲同族",
    "target":     "◎達標",
    "high_freq":  "■高頻",
}


def compute_labels(row: StockRow) -> list[str]:
    tags: list[str] = []
    if row.kd_weekly > 50 and row.ma20_slope > 0:
        tags.append(LABEL_DEFS["week_core"])
    if row.consec_up >= 5:
        tags.append(LABEL_DEFS["high_cons"])
    if row.vol_20d_max > 0 and row.volume >= row.vol_20d_max:
        tags.append(LABEL_DEFS["new_money"])
    if row.group_avg_change > 3.0:
        tags.append(LABEL_DEFS["same_group"])
    if row.target_price > 0 and row.close >= row.target_price:
        tags.append(LABEL_DEFS["target"])
    if row.intraday_range > 3.0:
        tags.append(LABEL_DEFS["high_freq"])
    return tags


# ── MASTER_POOL（基本面/技術面範本，收盤/量/法人由 real-time 覆蓋）──────────

# ⚠️ 以下為離線 fallback 用的基本面參考資料。
# close/change_pct/volume 在執行期間會被 enrich_with_realtime() / async_all_screener()
# 覆蓋為 TWSE 當日真實收盤。請勿將此處的 close 視為即時股價。
_POOL_RAW: list[dict] = [
    dict(stock_id="2330", name="台積電", sector="半導體"),
    dict(stock_id="2454", name="聯發科", sector="IC設計"),
    dict(stock_id="2303", name="聯電", sector="半導體"),
    dict(stock_id="3711", name="日月光投", sector="封裝測試"),
    dict(stock_id="6770", name="力積電", sector="半導體"),
    dict(stock_id="6415", name="矽力-KY", sector="散熱/電源"),
    dict(stock_id="3552", name="同亨", sector="散熱/電源"),
    dict(stock_id="3450", name="聯鈞", sector="散熱/電源"),
    dict(stock_id="3231", name="緯創", sector="伺服器"),
    dict(stock_id="2382", name="廣達", sector="伺服器"),
    dict(stock_id="6669", name="緯穎", sector="伺服器"),
    dict(stock_id="0056", name="元大高股息", sector="ETF"),
    dict(stock_id="2412", name="中華電", sector="電信"),
    dict(stock_id="2317", name="鴻海", sector="電子製造"),
    dict(stock_id="2884", name="玉山金", sector="金融"),
    dict(stock_id="8299", name="群聯", sector="IC設計"),
    dict(stock_id="6269", name="台郡", sector="電子零件"),
    dict(stock_id="3529", name="力旺", sector="IC設計"),
    dict(stock_id="6488", name="環球晶", sector="半導體材料"),
    dict(stock_id="2308", name="台達電", sector="電源/散熱"),
    dict(stock_id="2379", name="瑞昱", sector="IC設計"),
    dict(stock_id="1301", name="台塑", sector="石化"),
    dict(stock_id="2002", name="中鋼", sector="鋼鐵"),
    dict(stock_id="2409", name="友達", sector="面板"),
    dict(stock_id="3661", name="世芯-KY", sector="IC設計"),
    dict(stock_id="6547", name="南電", sector="PCB"),
    dict(stock_id="2049", name="上銀", sector="機器人"),
    dict(stock_id="1590", name="亞德客-KY", sector="機器人"),
    dict(stock_id="2356", name="英業達", sector="伺服器"),
    dict(stock_id="3443", name="創意電子", sector="IC設計"),
    dict(stock_id="6230", name="超眾", sector="散熱/電源"),
    dict(stock_id="2357", name="華碩", sector="電子製造"),
    dict(stock_id="2395", name="研華", sector="工業電腦"),
    dict(stock_id="2882", name="國泰金", sector="金融"),
    dict(stock_id="4904", name="遠傳", sector="電信"),
    dict(stock_id="00878", name="國泰永續高股息", sector="ETF"),
    dict(stock_id="0050", name="元大台灣50", sector="ETF"),
]

# 只有代號、名稱、族群；價格、籌碼、基本面一律來自公開資料，沒有就是沒有
def is_today(day: str) -> bool:
    """資料日是不是台北的今天。警報只能用今天的資料。"""
    from .daily_judgement import now_tpe
    return day == now_tpe().date().isoformat()


def _iso_day(d) -> str:
    """'1151211' 或 '20261211' → '2026-12-11'"""
    d = str(d or "")
    if len(d) == 7 and d.isdigit():
        d = str(int(d[:3]) + 1911) + d[3:]
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else ""


# pool 代碼集合（統一格式），用於快速查詢
_POOL_IDS: set[str] = {unify_ticker_format(d["stock_id"]) for d in _POOL_RAW}


# ── Real-time 補充（覆蓋靜態假資料）────────────────────────────────────────────

# 快取結構：{ts, prices:{code:{close,change_pct,volume}}, chips:{code:{...}}}
_rt_cache: dict = {"ts": None, "prices": {}, "chips": {}}
_RT_TTL_SECONDS = 300   # 5 分鐘快取
# TPEX 上次成功資料（用於 TPEX 失敗時的 fallback）
_tpex_last_prices: dict = {}


_fund: dict = {"day": None, "rows": {}}


async def _fetch_fund(client) -> None:
    """證交所開放資料：本益比、殖利率、月營收年增率、產業別。上櫃沒有就不顯示。"""
    today = datetime.now().date()
    if _fund["day"] == today:
        return
    rows: dict[str, dict] = {}

    def num(v) -> float:
        try:
            return float(str(v or "").replace(",", ""))
        except ValueError:
            return 0.0
    ok = 0
    for path, code_key, fields in (
            ("exchangeReport/BWIBBU_ALL", "Code", {"pe_ratio": "PEratio", "dividend_yield": "DividendYield"}),
            ("opendata/t187ap05_L", "公司代號", {"rev_yoy": "營業收入-去年同月增減(%)", "rev_mom": "營業收入-上月比較增減(%)"})):
        try:
            r = await client.get(f"https://openapi.twse.com.tw/v1/{path}")
            r.raise_for_status()
            for x in r.json():
                d = rows.setdefault(unify_ticker_format(x.get(code_key, "")), {})
                d.update({k: round(num(x.get(f)), 2) for k, f in fields.items()})
                if x.get("產業別"):
                    d["industry"], d["rev_month"] = x["產業別"], str(x.get("資料年月", ""))
            ok += 1
        except Exception as e:
            _log.warning("[fund] %s: %s", path, type(e).__name__)
    if rows:
        _fund["rows"] = rows
    if ok == 2:
        _fund["day"] = today


def common(code: str) -> bool:
    """普通股才算漲跌家數；權證、ETF、特別股不算。"""
    return len(code) == 4 and code.isdigit() and code[0] != "0"


_rt_lock: dict = {}          # 每個 event loop 一把鎖


async def _fetch_rt_cache() -> dict:
    """快取過期就重抓；同時很多人要也只抓一次，抓不到就隔一分鐘再試。"""
    def fresh() -> bool:
        now = datetime.now()
        ts, tried = _rt_cache.get("ts"), _rt_cache.get("tried")
        return bool(ts and (now - ts).total_seconds() < _RT_TTL_SECONDS or tried and (now - tried).total_seconds() < 60)
    if fresh():
        return _rt_cache
    loop = asyncio.get_running_loop()
    if loop not in _rt_lock:
        _rt_lock.clear()
        _rt_lock[loop] = asyncio.Lock()
    async with _rt_lock[loop]:
        if not fresh():
            await _load_rt_cache()
            _rt_cache["tried"] = datetime.now()
    return _rt_cache


async def _load_rt_cache() -> dict:
    """
    [FIX-1] 從 TWSE OpenAPI 批次抓取所有上市股票的今日收盤/量/法人。
    結果快取 5 分鐘，避免重複呼叫。
    """
    from .twse_service import _change, lots
    now = datetime.now()
    prices: dict[str, dict] = {}
    chips:  dict[str, dict] = {}

    try:
        import httpx
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            await _fetch_fund(client)

            # ── 收盤 / 量 ─────────────────────────────────────────────────
            try:
                r = await client.get(
                    "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
                )
                r.raise_for_status()
                for item in r.json():
                    code = unify_ticker_format(item.get("Code", ""))
                    if not code:
                        continue
                    try:
                        def _sf(v, default=0.0):
                            """安全解析 TWSE 欄位：處理 '--'、'X...' 等非數值格式"""
                            try:
                                return float(str(v or "").replace(",", ""))
                            except (ValueError, TypeError):
                                return default

                        close  = _sf(item.get("ClosingPrice"))

                        if close <= 0:
                            continue   # 無成交收盤，跳過

                        # 台股成交量單位為「股」，轉換為「張（1000股）」
                        prices[code] = {
                            "close":      close,
                            **_change(item.get("ClosingPrice"), item.get("Change")),
                            "market":     "上市",
                            **lots(item.get("TradeVolume")),   # 股 → 張（整數）
                            "name":       str(item.get("Name", "") or ""),
                            "date":       _iso_day(item.get("Date")),
                        }
                        _valid_ticker_cache.add(code)
                    except Exception as e:
                        pass
                _log.info("[RT] STOCK_DAY_ALL loaded %d stocks", len(prices))
            except Exception as e:
                _log.warning("[RT] STOCK_DAY_ALL failed: %s", e)

            if not chips:
                _log.info("[RT] 三大法人資料無法取得（T86 為盤後資料），改用 DB price_history 快取")
                try:
                    from datetime import date as _date, timedelta as _td
                    from ..models.database import AsyncSessionLocal as _ASL
                    from ..models.models import PriceHistory as _PH
                    from sqlalchemy import select as _sel, func as _func
                    cutoff = (_date.today() - _td(days=10)).isoformat()
                    async with _ASL() as _db:
                        _rows = await _db.execute(
                            _sel(
                                _PH.stock_code,
                                _func.sum(_PH.foreign_net).label("f"),
                                _func.sum(_PH.investment_trust_net).label("t"),
                                _func.sum(_PH.dealer_net).label("d"),
                            )
                            .where(_PH.date >= cutoff)
                            .where(_PH.foreign_net.isnot(None))
                            .group_by(_PH.stock_code)
                        )
                        for stock_code, f_sum, t_sum, d_sum in _rows.fetchall():
                            if stock_code:
                                chips[stock_code] = {
                                    "foreign_net": int(f_sum or 0),
                                    "trust_net":   int(t_sum or 0),
                                    "dealer_net":  int(d_sum or 0),
                                }
                    if chips:
                        _log.info("[RT] DB price_history chip fallback: %d stocks", len(chips))
                    else:
                        _log.info("[RT] DB price_history 無法人資料（Agent B 尚未執行），chip_5d 將為 0")
                except Exception as _dbe:
                    _log.warning("[RT] DB chip fallback failed: %s", _dbe)

            # ── TPEX 上櫃股收盤（補充上市以外的股票）─────────────────────────
            # 使用獨立 client（max_keepalive_connections=0）避免 TPEX chunked read 問題；
            # v2 為 v1 失敗時的 fallback。
            _TPEX_URLS = [
                "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
                "https://www.tpex.org.tw/openapi/v2/tpex_mainboard_daily_close_quotes",
            ]
            def _sf_tpex(v, default=0.0):
                try:
                    return float(str(v or "").replace(",", ""))
                except (ValueError, TypeError):
                    return default

            tpex_data = None
            for _tpex_url in _TPEX_URLS:
                for _attempt in range(2):   # 每個 URL 最多重試一次
                    try:
                        async with httpx.AsyncClient(
                            timeout=httpx.Timeout(connect=10, read=35, write=10, pool=5),
                            limits=httpx.Limits(max_keepalive_connections=0, max_connections=5),
                            follow_redirects=True,
                        ) as tpex_client:
                            r = await tpex_client.get(_tpex_url)
                        ct = r.headers.get("content-type", "")
                        if r.status_code == 200 and "json" in ct:
                            tpex_data = r.json()
                        elif r.status_code == 200:
                            _log.warning("[RT] TPEX %s non-JSON (%s)", _tpex_url.split("/")[-2], ct[:40])
                        else:
                            _log.warning("[RT] TPEX %s HTTP %d", _tpex_url.split("/")[-2], r.status_code)
                    except Exception as e:
                        _log.warning("[RT] TPEX %s attempt%d failed: %s", _tpex_url.split("/")[-2], _attempt + 1, e)
                        if _attempt == 0:
                            import asyncio as _asyncio
                            await _asyncio.sleep(2)
                            continue
                    break   # success or non-retryable error
                if tpex_data is not None:
                    break

            if tpex_data is not None:
                tpex_before = len(prices)
                tpex_fresh: dict = {}
                for item in tpex_data:
                    code = unify_ticker_format(item.get("SecuritiesCompanyCode", ""))
                    if not code or code in prices:   # 已有 TWSE 資料的不覆蓋
                        continue
                    try:
                        close  = _sf_tpex(item.get("Close"))
                        if close <= 0:
                            continue
                        entry = {
                            "close":      close,
                            **_change(item.get("Close"), item.get("Change")),
                            "market":     "上櫃",
                            **lots(item.get("TradingShares")),   # 股 → 張
                            "name":       str(item.get("CompanyName", "") or ""),
                            "date":       _iso_day(item.get("Date")),
                        }
                        prices[code] = entry
                        tpex_fresh[code] = entry
                        _valid_ticker_cache.add(code)
                    except Exception as e:
                        pass
                if tpex_fresh:
                    _tpex_last_prices.clear()
                    _tpex_last_prices.update(tpex_fresh)
                _log.info("[RT] TPEX added %d OTC stocks", len(prices) - tpex_before)
            else:
                # TPEX 失敗時用上次成功的快取補充 OTC 股
                if _tpex_last_prices:
                    fallback_added = 0
                    for code, entry in _tpex_last_prices.items():
                        if code not in prices:
                            prices[code] = entry
                            fallback_added += 1
                    _log.info("[RT] TPEX failed, using %d cached OTC stocks", fallback_added)
                else:
                    _log.warning("[RT] TPEX mainboard: all endpoints failed, OTC stocks skipped")

    except Exception as e:
        _log.error("[RT] httpx session failed: %s", e)

    if prices:
        # 成功取得資料 → 更新快取（含 ts，5分鐘內不重抓）
        _rt_cache.update({"ts": now, "prices": prices, "chips": chips})
        _log.info("[RT] cache updated: %d stocks total", len(prices))
    else:
        # TWSE 抓取失敗 → 保留舊快取，不更新 ts，下次呼叫立刻重試
        _log.warning("[RT] TWSE 抓取失敗（prices 為空），保留舊快取，ts 不更新")
        if chips and not _rt_cache.get("chips"):
            _rt_cache["chips"] = chips
    return _rt_cache


async def enrich_with_realtime(rows: list[StockRow]) -> list[StockRow]:
    """
    [FIX-1] 用 TWSE 真實資料覆蓋 MASTER_POOL 靜態假資料。
    覆蓋欄位：close / change_pct / volume / chip_5d（今日法人）
    若 API 無此代碼，保留 MASTER_POOL 資料並標記 _data_source = "pool"。
    """
    cache  = await _fetch_rt_cache()
    prices = cache.get("prices", {})
    chips  = cache.get("chips",  {})

    for row in rows:
        live = _live_row(unify_ticker_format(row.stock_id), prices, chips, row.day_rank)
        if live:
            row.__dict__.update({**live.__dict__, "tags": row.tags})
        else:
            row._data_source = "no_trade"
            row.close = row.change_pct = row.volume = row.chip_5d = row.chip_20d = row.foreign_net_5d = 0.0
    return rows


# ── _build_rows（改用 safe_build_row）────────────────────────────────────────

def _build_rows(raw_list: list[dict]) -> list[StockRow]:
    rows: list[StockRow] = []
    for i, d in enumerate(raw_list, 1):
        row = safe_build_row(d, rank=i)
        row.tags = compute_labels(row)
        rows.append(row)
    return rows


# ── 篩選器 ───────────────────────────────────────────────────────────────────

def _live_row(code: str, prices: dict, chips: dict, rank: int = 99) -> Optional[StockRow]:
    """一檔股票的真實資料；沒有收盤價或漲跌就回傳 None。分數只由當日漲跌與法人買賣超換算。"""
    p = prices.get(code) or {}
    close = float(p.get("close", 0) or 0)
    if close <= 0 or "change_pct" not in p:
        return None                     # 沒有漲跌資料也不排名，不當成平盤
    chg, known, c = float(p.get("change_pct", 0) or 0), _POOL_FUNDAMENTAL.get(code, {}), chips.get(code) or {}
    inst = float((c.get("foreign_net", 0) or 0) + (c.get("trust_net", 0) or 0))
    fund = _fund["rows"].get(code, {})
    mom = max(0, min(100, 50 + chg * 5))
    chip = max(0, min(100, 50 + inst / 500)) if inst else mom          # 沒有籌碼就只看漲跌
    return safe_build_row({
        "stock_id": code, "name": known.get("name") or p.get("name") or code,
        "sector": known.get("sector") or _CODE_SECTOR.get(code) or fund.get("industry") or "其他",
        "close": close, "change_pct": chg, "volume": float(p.get("volume", 0) or 0), "chip_5d": inst,
        "momentum_score": mom, "chip_score_v": chip, "model_score": round((mom + chip) / 2, 1),
        **{k: fund.get(k, 0.0) for k in ("rev_yoy", "rev_mom", "dividend_yield", "pe_ratio")},
        "_data_source": "twse_live"}, rank=rank)


def _market_rows(cache: dict, limit: int) -> list[StockRow]:
    """全市場普通股（4 位數字），成交量 200 張以上。"""
    rows = [r for code in cache.get("prices", {}) if re.match(r"^[1-9]\d{3}$", code)
            and (r := _live_row(code, cache["prices"], cache.get("chips", {}))) and r.volume >= 200]
    rows.sort(key=lambda r: r.model_score * 0.6 + max(0, r.change_pct) * 0.4, reverse=True)
    return rows[:limit]


_AI_SECTORS = {"伺服器", "IC設計", "散熱/電源", "電源/散熱", "半導體", "AI", "機器人"}


def _pick(t: str, rows: list[StockRow], sector: str = "") -> list[StockRow]:
    """依類型篩選排序。需要的真實資料沒有時，回傳空清單或明說，不拿別的數字頂替。"""
    if t == "momentum":
        return sorted(rows, key=lambda r: r.change_pct, reverse=True)
    if t == "value":
        return sorted((r for r in rows if r.dividend_yield > 0 and r.pe_ratio > 0), key=lambda r: r.dividend_yield, reverse=True)
    if t == "chip":
        rows = [r for r in rows if r.chip_5d]
        if not rows:
            no_data("法人買賣超")
        return sorted(rows, key=lambda r: r.chip_5d, reverse=True)
    if t == "breakout":
        no_data("技術突破（歷史高點）")
    if t in ("ai", "ai族群"):
        return [r for r in rows if r.sector in _AI_SECTORS]
    if t == "sector":
        sec = (sector or "半導體").strip().lower()
        return [r for r in rows if sec in r.sector.lower() or r.sector.lower() in sec]
    return rows


def momentum_screener(limit: int = 50) -> list[StockRow]:
    return _pick("momentum", all_screener(5000))[:limit]


def value_screener(limit: int = 50) -> list[StockRow]:
    return _pick("value", all_screener(5000))[:limit]


def chip_screener(limit: int = 50) -> list[StockRow]:
    return _pick("chip", all_screener(5000))[:limit]


def breakout_screener(limit: int = 50) -> list[StockRow]:
    return _pick("breakout", all_screener(5000))[:limit]


def all_screener(limit: int = 50) -> list[StockRow]:
    """全市場；快取還沒有資料就是空清單，不回傳假股價。"""
    return _market_rows(_rt_cache, limit)


def favorites_screener(stock_ids: list[str]) -> list[StockRow]:
    """
    [FIX-4] 我的最愛篩選器：
    - 統一代碼格式後比對 MASTER_POOL
    - 未知代碼改用 safe_build_row + 警告，不再填錯誤假資料
    """
    clean_ids = [unify_ticker_format(sid) for sid in stock_ids]
    rows: list[StockRow] = []

    for i, sid in enumerate(clean_ids, 1):
        pool_entry = safe_lookup(sid)
        if pool_entry:
            row = safe_build_row(pool_entry, rank=i)
        else:
            ScreenerLogger.log_unknown_ticker(sid, "not in MASTER_POOL; using minimal placeholder")
            row = safe_build_row({
                "stock_id":   sid,
                "name":       f"[{sid}]",   # 明確標示是未知代碼
                "sector":     "自選",
                "close":      0.0,           # 0 表示「待 API 補充」
                "change_pct": 0.0,
                "volume":     0.0,
                "chip_5d":    0.0,
                "chip_20d":   0.0,
                "_data_source": "placeholder",
            }, rank=i)
        row.tags = compute_labels(row)
        rows.append(row)

    return rows


# ── custom_screener（[FIX-3] 修復 regex）────────────────────────────────────

def _to_half_width(text: str) -> str:
    """全形數字/符號 → 半形"""
    return unicodedata.normalize("NFKC", text)


def _parse_number(s: str) -> Optional[float]:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


# 條件 regex 定義（順序無關，全部嘗試）
_CONDITION_PATTERNS: list[tuple[str, str, str]] = [
    # (pattern, field, op)
    (r"外資連買\s*(\d+\.?\d*)\s*[天日]",           "foreign_buy_days",  "gte"),
    (r"外資連賣\s*(\d+\.?\d*)\s*[天日]",           "foreign_buy_days",  "lte_neg"),
    (r"殖利率\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",        "dividend_yield",    "gte"),
    (r"殖利率\s*[<＜≤]{1,2}\s*(\d+\.?\d*)",        "dividend_yield",    "lte"),
    (r"漲幅\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",          "change_pct",        "gte"),
    (r"漲幅\s*[<＜≤]{1,2}\s*(\d+\.?\d*)",          "change_pct",        "lte"),
    (r"跌幅\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",          "change_pct",        "lte_neg"),
    (r"本益比\s*[<＜≤]{1,2}\s*(\d+\.?\d*)",        "pe_ratio",          "lte"),
    (r"本益比\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",        "pe_ratio",          "gte"),
    (r"eps成長\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",       "eps_growth",        "gte"),
    (r"eps成長\s*[<＜≤]{1,2}\s*(\d+\.?\d*)",       "eps_growth",        "lte"),
    (r"營收年增\s*[>＞≥]{1,2}\s*(\d+\.?\d*)",      "rev_yoy",           "gte"),
    (r"法人買超",                                   "chip_5d",           "positive"),
    (r"法人賣超",                                   "chip_5d",           "negative"),
    (r"突破",                                       "breakout_pct",      "positive"),
]

# 族群關鍵字對應 sector
_SECTOR_KEYWORDS: dict[str, list[str]] = {
    "伺服器": ["伺服器", "server", "ai伺服器"],
    "散熱/電源": ["散熱", "電源", "cooling"],
    "半導體": ["半導體", "晶圓", "semiconductor"],
    "IC設計": ["ic設計", "ic design", "設計"],
    "電信": ["電信", "telecom"],
    "金融": ["金融", "銀行", "保險"],
}


async def custom_screener(conditions: str, api_key: str = "") -> list[StockRow]:
    """
    [FIX-3] AI 自訂條件篩選器。
    修復：
    - 全形數字統一轉換
    - 正確匹配 天/日
    - 族群關鍵字篩選
    - fallback 改為按 model_score 排序，不再回傳未排序全部
    """
    raw_conditions = conditions
    conditions = _to_half_width(conditions).lower().strip()

    pool = await async_all_screener(5000)
    filters_applied: list[str] = []

    # ── 套用所有條件 regex ────────────────────────────────────────────────
    for pattern, field, op in _CONDITION_PATTERNS:
        m = re.search(pattern, conditions)
        if m and field in _NO_SOURCE:
            no_data(_NO_SOURCE[field])
        if m and field in ("rev_yoy", "dividend_yield", "pe_ratio"):
            pool = [d for d in pool if getattr(d, field)]          # 沒有資料的不算符合

        if op == "positive" and re.search(pattern, conditions):
            before = len(pool)
            pool = [d for d in pool if getattr(d, field) > 0]
            filters_applied.append(f"{field}>0 (kept {len(pool)}/{before})")
            continue

        if op == "negative" and re.search(pattern, conditions):
            before = len(pool)
            pool = [d for d in pool if getattr(d, field) < 0]
            filters_applied.append(f"{field}<0 (kept {len(pool)}/{before})")
            continue

        if not m:
            continue

        val = _parse_number(m.group(1))
        if val is None:
            continue

        ScreenerLogger.log_regex_match(pattern, conditions, val)
        before = len(pool)

        if op == "gte":
            pool = [d for d in pool if getattr(d, field) >= val]
        elif op == "lte":
            pool = [d for d in pool if getattr(d, field) <= val]
        elif op == "lte_neg":
            pool = [d for d in pool if getattr(d, field) <= -val]

        filters_applied.append(f"{field} {op} {val} (kept {len(pool)}/{before})")

    for sector, keywords in _SECTOR_KEYWORDS.items():
        if any(kw in conditions for kw in keywords):
            pool = _pick("sector", pool, sector)
            filters_applied.append(f"sector={sector} (kept {len(pool)})")
            break

    if not filters_applied:
        raise NoRealData("看不懂這個條件。可以用：漲幅、跌幅、殖利率、本益比、營收年增、法人買超、族群名稱")
    _log.info("[custom] conditions=%r filters=%s result=%d", raw_conditions, filters_applied, min(len(pool), 20))
    return pool[:20]


_NO_SOURCE = {"eps_growth": "EPS 成長", "foreign_buy_days": "外資連續買賣天數", "breakout_pct": "技術突破（歷史高點）"}


# ── 篩選器統一入口 ────────────────────────────────────────────────────────────

async def async_run_screener(
    screen_type: str,
    sector: str = "",
    stock_ids: list[str] = None,
    limit: int = 50,
) -> list[StockRow]:
    """
    非同步篩選入口 — 永遠使用 TWSE 即時全市場池。

    所有篩選類型都先呼叫 async_all_screener() 取得含真實收盤價的完整市場池，
    再依篩選類型套用排序 / 過濾，確保回傳的股價絕對是當日真實收盤。
    """
    t = screen_type.lower().strip()

    if t == "favorites":
        rows = favorites_screener(stock_ids or [])
        rows = await enrich_with_realtime(rows)
        ScreenerLogger.log_call(t, "", rows)
        return rows

    rows = _pick(t, await async_all_screener(5000), sector)[:limit]
    ScreenerLogger.log_call(t, sector, rows[:5])
    return rows


def run_screener(
    screen_type: str,
    sector: str = "",
    stock_ids: list[str] = None,
    limit: int = 50,
) -> list[StockRow]:
    """
    同步篩選入口（使用 MASTER_POOL 靜態資料）。
    呼叫方若需真實資料，再呼叫 await enrich_with_realtime(rows)。
    新程式請改用 await async_run_screener() 以確保股價正確。
    """
    t = screen_type.lower().strip()
    rows = favorites_screener(stock_ids or []) if t == "favorites" else _pick(t, all_screener(5000), sector)[:limit]
    ScreenerLogger.log_call(t, sector, rows)
    return rows


# ── 分頁 ─────────────────────────────────────────────────────────────────────

PAGE_SIZE = 20


def paginate(rows: list[StockRow], page: int = 1, page_size: int = PAGE_SIZE) -> tuple[list[StockRow], int]:
    """
    [FIX-5] 分頁切片。
    確保 page 從 1 開始，不回傳空列表。
    回傳 (本頁資料, 總頁數)。
    """
    if not rows:
        return [], 1
    total_pages = max(1, math.ceil(len(rows) / page_size))
    page = max(1, min(page, total_pages))
    start = (page - 1) * page_size
    end   = start + page_size
    page_rows = rows[start:end]
    _log.debug("[paginate] page=%d/%d rows=%d→%d",
               page, total_pages, len(rows), len(page_rows))
    return page_rows, total_pages


# ── 標籤對應 ─────────────────────────────────────────────────────────────────

SCREENER_LABELS = {
    "momentum":  "動能選股",
    "value":     "存股選股",
    "chip":      "籌碼選股",
    "breakout":  "技術突破",
    "ai":        "AI族群",
    "sector":    "指定族群",
    "all":       "全維度綜合",
    "favorites": "我的最愛",
    "custom":    "自訂條件",
}


def get_label(screen_type: str, sector: str = "") -> str:
    base = SCREENER_LABELS.get(screen_type.lower(), screen_type)
    if sector and screen_type.lower() == "sector":
        base = f"{sector}族群"
    return base


# ── 動態全市場股票池（非同步，從 TWSE 取全部股票）─────────────────────────────

# MASTER_POOL 基本面查詢字典（供動態池合併用）
_POOL_FUNDAMENTAL: dict[str, dict] = {
    unify_ticker_format(d["stock_id"]): d
    for d in _POOL_RAW
}

# 族群分類（供未在 MASTER_POOL 的股票使用）
_CODE_SECTOR: dict[str, str] = {
    "2330": "半導體", "2303": "半導體", "2379": "IC設計", "2454": "IC設計",
    "3711": "封裝測試", "6770": "半導體", "6488": "半導體材料",
    "2382": "伺服器", "6669": "伺服器", "3231": "伺服器",
    "3324": "散熱/電源", "8097": "散熱/電源", "6415": "散熱/電源",
    "2308": "電源/散熱", "3552": "散熱/電源",
    "8046": "PCB",    "3037": "PCB",    "2383": "PCB",
    "2317": "電子製造", "2357": "電子製造",
    "2412": "電信",   "4904": "電信",
    "0050": "ETF",    "0056": "ETF",    "00878": "ETF",
    "2884": "金融",   "2882": "金融",   "2886": "金融",
    "2002": "鋼鐵",   "1301": "石化",
}


async def async_all_screener(limit: int = 300) -> list[StockRow]:
    """
    動態全市場選股：從 TWSE 即時資料建構完整股票池。

    - 對 MASTER_POOL 中的股票：用真實收盤/量/法人覆蓋，保留基本面分數
    - 對其他 TWSE 股票：用即時資料 + 技術面估算分數（model_score 由漲跌+法人推算）
    - 過濾：成交量 < 500 張 / 收盤 <= 0 / 無效代碼 → 排除

    比 all_screener() 多出幾百支有效交易股票。
    """
    rows = _market_rows(await _fetch_rt_cache(), limit)
    if not rows:
        _log.warning("[async_screener] no live prices available, returning empty")
    return rows

"""每日判斷 — 07:40 掃描、08:45 推播、15:00 收盤更新。

原則（docs/DAILY-JUDGEMENT.md）：
- 沒有通過驗證的策略就寫「今天不做新單」，觀察名單不是買進建議。
- 每一段資料抓不到就明說，不補假資料。
- 模擬帳戶的規則在建立當下凍結，之後只用真實日線重播，不回頭改。
"""
from __future__ import annotations

import asyncio
import html
import math
import re
import time
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from loguru import logger

from ..utils.data_dir import data_file, read_json, write_json

TPE = ZoneInfo("Asia/Taipei")
OPENAPI = "https://openapi.twse.com.tw/v1"
UA = {"User-Agent": "Mozilla/5.0"}
PAPER_FILE, CALENDAR_FILE = "paper_account.json", "market_calendar.json"

# 通過完整驗證（含 >=50 筆紙上前瞻）的策略才可以加進來。2026-12-13 的 8 項測試全部未通過。
QUALIFIED_STRATEGIES: tuple[str, ...] = ()

UNIVERSE, MAX_WATCH, MAX_ATR = 170, 5, 0.08
MAX_FAILED = 8                       # 超過 5% 抓不到，排名就不可信
ACTIVE = ("watch", "armed", "open")
RULES = 2                            # 規則版本；改規則就加一，舊帳封存、重新計
COST = 0.00785                       # 手續費 0.1425%x2 + 證交稅 0.3% + 滑價 0.1%x2
ETF_COST = 0.00585                   # 0050 對照組：證交稅 0.1%，其餘相同
PENDING_DAYS, HOLD_DAYS, PAPER_GOAL = 10, 40, 50
# 開放 API 在年底只給下一年度，本年剩下的休市日寫在這裡
EXTRA_HOLIDAYS, EXTRA_YEARS = {"2026-12-25"}, {2026}
NEWS_WORDS = ("台股", "美股", "外資", "台積", "聯準會", "升息", "降息", "央行", "台指", "半導體", "輝達", "大盤", "投信", "關稅", "台幣", "新台幣")


def now_tpe() -> datetime:
    return datetime.now(TPE)


def num(x) -> float:
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


# ── 抓資料 ────────────────────────────────────────────────────────────────────

async def _json(c: httpx.AsyncClient, url: str, **kw):
    for k in range(3):
        try:
            r = await c.get(url, headers=UA, **kw)
            r.raise_for_status()
            return r.json()
        except Exception:
            if k == 2:
                raise
            await asyncio.sleep(1.5 * (k + 1))


def parse_bars(payload: dict, tz: str = "Asia/Taipei") -> list[dict]:
    d = payload["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    adj = (d["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
    day = lambda t: datetime.fromtimestamp(t, ZoneInfo(tz)).date().isoformat()
    splits = [(day(s["date"]), s["numerator"] / s["denominator"]) for s in (d.get("events") or {}).get("splits", {}).values()]
    out: dict[str, dict] = {}
    for i, t in enumerate(d.get("timestamp") or []):
        row = [q[k][i] for k in ("open", "high", "low", "close")]
        if any(v is None or v <= 0 for v in row) or adj[i] is None:
            continue
        ds = day(t)
        # u：分割後 Yahoo 會改寫舊價格，乘 u 才是當天真正的成交價
        out[ds] = dict(u=math.prod(r for s, r in splits if ds < s), d=ds, o=row[0], h=row[1], l=row[2], c=row[3], v=q["volume"][i] or 0, f=adj[i] / row[3])
    return [out[k] for k in sorted(out)]


def completed(bars: list[dict], now: datetime) -> list[dict]:
    """只留已收盤的日線；Yahoo 約延遲 20 分鐘，14:30 前的當日線不算數。"""
    today = now.date().isoformat()
    return bars if (now.hour, now.minute) >= (14, 30) else [b for b in bars if b["d"] < today]


async def bars_of(c: httpx.AsyncClient, code: str) -> list[dict]:
    """台股代號：先上市再上櫃。"""
    err: Exception | None = None
    for suffix in (".TW", ".TWO"):
        try:
            b = parse_bars(await _json(c, f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}",
                                       params={"range": "1y", "interval": "1d", "events": "split"}))
            if b:
                return completed(b, now_tpe())
        except Exception as e:
            err = e
    raise RuntimeError(f"no price history for {code}: {err}")


async def index_bars(c: httpx.AsyncClient, symbol: str, tz: str, rng: str = "2y") -> list[dict]:
    return parse_bars(await _json(c, f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                                  params={"range": rng, "interval": "1d"}), tz)


async def closed_days(c: httpx.AsyncClient) -> tuple[set[str], set[int]]:
    """(休市日, 有資料的年度)。抓不到就用上次存下來的。"""
    path = data_file(CALENDAR_FILE)
    known = read_json(path, {})
    try:
        for r in await _json(c, f"{OPENAPI}/holidaySchedule/holidaySchedule"):
            raw = str(r.get("Date", ""))
            d = f"{int(raw[:-4]) + 1911}-{raw[-4:-2]}-{raw[-2:]}"
            known[d] = "交易日" in r.get("Name", "")          # 「開始交易日」「最後交易日」有開盤
        write_json(path, known)
    except Exception as e:
        logger.warning(f"[judgement] holiday list unavailable, use the saved one: {type(e).__name__}")
    return {d for d, is_open in known.items() if not is_open} | EXTRA_HOLIDAYS, {int(d[:4]) for d in known} | EXTRA_YEARS


def _open(d: date, cal: tuple[set[str], set[int]]) -> bool | None:
    if d.weekday() >= 5 or d.isoformat() in cal[0]:
        return False
    return True if d.year in cal[1] else None


async def is_trading_day(c: httpx.AsyncClient, d: date) -> bool | None:
    """None = 沒有那一年的休市表，無法確認。"""
    return False if d.weekday() >= 5 else _open(d, await closed_days(c))


def last_session(now: datetime, cal: tuple[set[str], set[int]]) -> str:
    """最近一個應該已經收盤的交易日（不含颱風等臨時停市）。"""
    d = now.date() if (now.hour, now.minute) >= (14, 30) else now.date() - timedelta(days=1)
    while _open(d, cal) is False:
        d -= timedelta(days=1)
    return d.isoformat()


def mark_closed(days: list[str]) -> None:
    """臨時停市（颱風）記進休市表。"""
    path = data_file(CALENDAR_FILE)
    write_json(path, {**read_json(path, {}), **{d: False for d in days}})


def session_list(start: str, end: str, cal: tuple[set[str], set[int]], *seen: list[dict]) -> list[str]:
    """start 到 end 的交易日 = 休市表上有開盤的日子 ∪ 任何來源真的有日線的日子。"""
    d, out = date.fromisoformat(start), {b["d"] for bars in seen for b in bars if start <= b["d"] <= end}
    while d.isoformat() <= end:
        if _open(d, cal) is not False:
            out.add(d.isoformat())
        d += timedelta(days=1)
    return sorted(out)


# ── 計算 ──────────────────────────────────────────────────────────────────────

def _mean(x):
    return sum(x) / len(x)


def atr14(b: list[dict]) -> float:
    return _mean([max(y["h"] - y["l"], abs(y["h"] - x["c"]), abs(y["l"] - x["c"])) for x, y in zip(b[-15:-1], b[-14:])])


def adjusted(bars: list[dict]) -> list[dict]:
    """還原權息，並以最後一天為基準，讓最後的價位等於市價。"""
    last = bars[-1]["f"]
    return [{**b, **{k: b[k] * b["f"] / last for k in "ohlc"}} for b in bars]


def market_risk(b: list[dict]) -> dict:
    c = [x["c"] for x in b]
    m60, m200 = _mean(c[-60:]), _mean(c[-200:])
    level = "高" if c[-1] < m200 else "中" if c[-1] < m60 else "低"
    return dict(d=b[-1]["d"], close=c[-1], chg=c[-1] / c[-2] - 1, high=c[-1] / max(c[-240:]) - 1,
                above60=c[-1] >= m60, above200=c[-1] >= m200, level=level)


def technical(bars: list[dict], market: list[dict]) -> dict | None:
    """觀察條件：站上 60 日線、20>60 日線、60 日線上彎、60 日表現勝過大盤、波動不過大。"""
    if len(bars) < 130:
        return None
    b = adjusted(bars)
    c = [x["c"] for x in b]
    m20, m60, old60 = _mean(c[-20:]), _mean(c[-60:]), _mean(c[-70:-10])
    mk = {x["d"]: x["c"] for x in market}
    d0, d1 = b[-61]["d"], b[-1]["d"]
    if d0 not in mk or d1 not in mk:
        return None
    rs = c[-1] / c[-61] - mk[d1] / mk[d0]
    atr = atr14(b)
    if not (c[-1] > m60 and m20 > m60 and m60 > old60 and rs > 0 and atr / c[-1] <= MAX_ATR):
        return None
    trigger = max(x["h"] for x in b[-20:])
    risk = 2 * atr
    return dict(close=c[-1], rs=rs, trigger=trigger, stop=trigger - risk, t1=trigger + risk, t2=trigger + 2 * risk)


def _tick(p: float) -> float:
    return next((t for top, t in ((10, .01), (50, .05), (100, .1), (500, .5), (1000, 1)) if p < top), 5)


def limits(ref: float) -> tuple[float, float]:
    """(漲停價, 跌停價)：參考價 ±10%，漲停往下、跌停往上取到升降單位。"""
    up, down = ref * 1.1, ref * 0.9
    tu, td = _tick(up), _tick(down)
    return math.floor(up / tu + 1e-6) * tu, math.ceil(down / td - 1e-6) * td


def _ref(p: dict, b: dict) -> float:
    """前一日收盤換成當日參考價（除權息會反映在還原係數）。"""
    return p["c"] * p["f"] / b["f"]


def limit_up_open(p: dict, b: dict) -> bool:
    u = b.get("u", 1)
    up = limits(_ref(p, b) * u)[0]
    return b["o"] * u >= up - _tick(up) / 2


def locked_down(p: dict, b: dict) -> bool:
    """整天鎖跌停，賣不掉。"""
    u = b.get("u", 1)
    down = limits(_ref(p, b) * u)[1]
    return b["h"] == b["l"] and b["c"] * u <= down + _tick(down) / 2


def replay(idea: dict, bars: list[dict], sessions: list[str] | None = None) -> dict:
    """由凍結的價位重播真實日線。收盤站上確認價 → 下一個交易日開盤模擬買進。

    - 價格全部換成建立當天的基準（除權息、分割都用還原係數），凍結價位本身不動。
    - sessions 是大盤的交易日；個股少了任何一天就停在那之前（gap），不拿後面的日子頂替。
    - 開盤價先成交；盤中兩邊都碰到算停損；整天鎖跌停賣不掉，到期也順延。
    """
    base = next((b for b in bars if b["d"] == idea["d"]), None)
    if base is None:
        raise ValueError("no bar for the day the idea was made")
    k0 = idea["close"] / base["c"] / base["f"]
    made = idea.get("made", "")[:10]
    if any(idea["d"] < d < made for d in [*(b["d"] for b in bars), *(sessions or [])]):       # 建立之前其實還有一個交易日，等於事後補記
        return {"status": "void", "scale": 1.0}
    raw = [b for b in bars if b["d"] > idea["d"]]
    gap = False
    if sessions is not None:
        need = [s for s in sessions if s > idea["d"]]
        good = 0
        while good < min(len(raw), len(need)) and raw[good]["d"] == need[good]:
            good += 1
        gap, raw = good < len(need), raw[:good]
    x = [{**b, **{k: b[k] * b["f"] * k0 for k in "ohlc"}} for b in raw]
    eps = 1e-9 * idea["close"]          # 換算的浮點誤差
    res: dict = {"scale": 1 / (k0 * bars[-1]["f"]), **({"gap": True} if gap else {})}

    entry = next((k + 1 for k, b in enumerate(x[:PENDING_DAYS]) if b["c"] >= idea["trigger"] - eps), None)
    if entry is None:
        return {**res, "status": "expired" if len(x) >= PENDING_DAYS else "watch"}
    if entry >= len(x):
        return {**res, "status": "armed"}
    if limit_up_open(raw[entry - 1], raw[entry]):
        return {**res, "status": "skipped", "why": "漲停買不到"}
    e, stop = x[entry]["o"], idea["stop"]
    if e <= stop + eps or e >= idea["t2"] - eps:
        return {**res, "status": "skipped", "why": "開盤跳空超出範圍"}
    res |= {"entry": e, "entry_d": x[entry]["d"]}
    for k, b in enumerate(x[entry:]):
        locked = locked_down(raw[entry + k - 1], raw[entry + k])
        out = None
        if b["o"] >= idea["t2"] - eps or (b["o"] <= stop + eps and not locked):
            out = b["o"]
        elif b["l"] <= stop + eps and not locked:
            out = stop
        elif b["h"] >= idea["t2"] - eps:
            out = idea["t2"]
        elif k >= HOLD_DAYS - 1 and not locked:
            out = b["c"]
        if out is not None:
            return {**res, "status": "closed", "exit": out, "exit_d": b["d"], "ret": out / e - 1 - COST}
        if b["h"] >= idea["t1"] - eps:
            stop = max(stop, e)
    return {**res, "status": "open", "stop_now": stop, "ret": x[-1]["c"] / e - 1 - COST}


def benchmark(bars: list[dict], d0: str, d1: str) -> float | None:
    """同期 0050：進場日開盤買、出場日收盤賣，含息、扣成本。"""
    x = {b["d"]: b for b in bars}
    if d0 not in x or d1 not in x:
        return None
    return (x[d1]["c"] * x[d1]["f"]) / (x[d0]["o"] * x[d0]["f"]) - 1 - ETF_COST


def paper_stats(ideas: list[dict]) -> dict:
    done = [i["state"] for i in ideas if i["state"]["status"] == "closed"]
    both = [s for s in done if s.get("bench") is not None]
    return dict(closed=len(done), open=sum(i["state"]["status"] == "open" for i in ideas),
                win=sum(s["ret"] > 0 for s in done) / len(done) if done else 0, avg=_mean([s["ret"] for s in done]) if done else 0,
                pairs=len(both), pair_avg=_mean([s["ret"] for s in both]) if both else None,
                bench=_mean([s["bench"] for s in both]) if both else None)


def load_paper() -> dict:
    """模擬帳戶與當天掃描放在同一個檔，一次寫入。檔案壞掉就停，不當成全新的帳戶。"""
    path = data_file(PAPER_FILE)
    paper = read_json(path, None)
    if paper is None:
        if list(path.parent.glob(path.name + ".corrupt-*")):
            raise RuntimeError("paper account file is damaged")
        return {"rules": RULES, "ideas": [], "scan": {}}
    if not (isinstance(paper, dict) and isinstance(paper.get("ideas"), list) and all(isinstance(i, dict) and "state" in i for i in paper["ideas"])):
        raise RuntimeError("paper account file is damaged")
    if paper.get("rules") != RULES:                    # 舊規則的紀錄封存，不混在一起算
        n = 1
        while (kept := path.with_name(f"paper_account.rules{paper.get('rules', 1)}.{n}.json")).exists():
            n += 1
        path.replace(kept)
        logger.warning("[judgement] rules changed: the old paper account is archived, counting restarts")
        return {"rules": RULES, "ideas": [], "scan": {}}
    return {"scan": {}, **paper}


def done_today(scan: dict) -> bool:
    return str(scan.get("made", ""))[:10] == now_tpe().date().isoformat() and not scan.get("missing")


def may_add(now: datetime, cal: tuple[set[str], set[int]]) -> bool:
    """開盤後到收盤資料完成前不新增：那時候已經看得到當天的價格。"""
    return _open(now.date(), cal) is False or not (9, 0) <= (now.hour, now.minute) < (14, 30)


# ── 早上掃描 ──────────────────────────────────────────────────────────────────

_scan_lock = asyncio.Lock()


async def run_scan() -> dict:
    """更新觀察名單與模擬帳戶，結果寫入資料夾。大盤資料拿不到就丟例外，不寫入半套結果。"""
    async with _scan_lock, httpx.AsyncClient(timeout=25) as c:
        now = now_tpe()
        paper = load_paper()
        market = completed(await index_bars(c, "%5ETWII", "Asia/Taipei"), now)
        if len(market) < 200:
            raise RuntimeError("market history too short")
        scan: dict = {"made": now.isoformat(timespec="minutes"), "market": market_risk(market), "missing": []}
        cal = await closed_days(c)
        session, expected = market[-1]["d"], last_session(now, cal)
        bench: list[dict] = []
        try:
            bench = await bars_of(c, "0050")
        except Exception as e:
            logger.warning(f"[judgement] 0050: {type(e).__name__}")
            scan["missing"].append("0050 對照")
        # 大盤、0050、證交所三邊都停在同一天，才當成臨時停市
        if session < expected and bench and bench[-1]["d"] == session and await _exchange_day(c) == session:
            off = [d for d in session_list(session, expected, cal) if d > session]
            logger.warning(f"[judgement] exchange has no data for {off}: treated as closed")
            mark_closed(off)
            cal = await closed_days(c)
            expected = last_session(now, cal)
        ideas = paper["ideas"]

        for it in ideas:
            st = it["state"]
            if st["status"] in ACTIVE:
                try:
                    b = await bars_of(c, it["code"])
                    st = replay(it, b, session_list(it["d"], session, cal, market, bench))
                    it.update(state=st, last=b[-1]["c"], last_d=b[-1]["d"])
                    if st.get("gap"):
                        scan["missing"].append(f"{it['code']}（日線缺天，先停在缺的那天之前）")
                except Exception as e:
                    logger.warning(f"[judgement] paper {it['code']}: {type(e).__name__}")
                    scan["missing"].append(it["code"])
            if st["status"] == "closed" and st.get("bench") is None and bench:
                st["bench"] = benchmark(bench, st["entry_d"], st["exit_d"])

        found: list[dict] = []
        good = False
        if not may_add(now, cal):
            logger.info("[judgement] market is open: existing ideas only")
        elif session != expected:      # 用舊收盤選股，等於事後補記
            scan["missing"].append(f"{md(expected)} 大盤收盤（今天不新增觀察股）")
        else:
            try:
                found, failed = await _candidates(c, market, session)
                scan["checked"] = UNIVERSE - failed
                if failed > MAX_FAILED:
                    scan["missing"].append("選股掃描（資料不足，今天不新增）")
                    found = []
                else:
                    good = may_add(now_tpe(), cal)         # 掃太久跨過開盤也不算
            except Exception as e:
                logger.error(f"[judgement] screen failed: {type(e).__name__}: {e}")
                scan["missing"].append("選股掃描")
        if good:      # 同一天重掃：還沒開始的名單整批換成比較完整的這次
            ideas = [i for i in ideas if not (i["state"]["status"] == "watch" and i["d"] == session and i["made"][:10] == scan["made"][:10])]
        have = {i["code"] for i in ideas if i["state"]["status"] in ACTIVE}
        for f in found if good else []:
            if len([i for i in ideas if i["state"]["status"] in ("watch", "armed")]) >= MAX_WATCH:
                break
            if f["code"] not in have:
                ideas.append({**f, "d": session, "made": scan["made"], "last": f["close"], "last_d": session, "state": {"status": "watch", "scale": 1.0}})
                have.add(f["code"])
        write_json(data_file(PAPER_FILE), {"rules": RULES, "scan": scan, "ideas": ideas})
        logger.info(f"[judgement] scan {session}: {len(found)} candidates, {len(ideas)} ideas, missing {len(scan['missing'])}")
        return scan


async def _exchange_day(c) -> str | None:
    """證交所開放資料最新一份日成交是哪一天。"""
    try:
        raw = (await _json(c, f"{OPENAPI}/exchangeReport/STOCK_DAY_ALL"))[0]["Date"]
        return f"{int(raw[:-4]) + 1911}-{raw[-4:-2]}-{raw[-2:]}"
    except Exception as e:
        logger.warning(f"[judgement] exchange date: {type(e).__name__}")
        return None


async def _candidates(c, market, session) -> tuple[list[dict], int]:
    day, rev, punish = await asyncio.gather(
        _json(c, f"{OPENAPI}/exchangeReport/STOCK_DAY_ALL"),
        _json(c, f"{OPENAPI}/opendata/t187ap05_L"),
        _json(c, f"{OPENAPI}/announcement/punish"))
    roc = f"{int(session[:4]) - 1911}{session[5:7]}{session[8:]}"
    day = [r for r in day if r.get("Date") == roc]
    grow = {r["公司代號"]: (num(r.get("營業收入-去年同月增減(%)")), num(r.get("累計營業收入-前期比較增減(%)"))) for r in rev}
    if len(grow) < 800 or not punish:
        raise RuntimeError("revenue or disposition list incomplete")
    bad = {str(r.get("Code", "")) for r in punish}
    rows = [r for r in day if re.fullmatch(r"[1-9]\d{3}", r.get("Code", "")) and num(r.get("ClosingPrice")) > 0]
    rows = sorted(rows, key=lambda r: -num(r["TradeValue"]))[:UNIVERSE]
    if len(rows) < UNIVERSE:
        raise RuntimeError(f"daily list for {session} incomplete")
    if sum(r["Code"] not in grow for r in rows) > 20:      # 金控本來就不在這份月營收檔裡（約 8 檔），再多就是檔案不完整
        raise RuntimeError("revenue list incomplete")
    gate, failed = asyncio.Semaphore(5), 0

    async def one(r):
        nonlocal failed
        code = r["Code"]
        try:
            async with gate:
                b = await bars_of(c, code)
            if not b or b[-1]["d"] != session:
                raise RuntimeError("stale")
        except Exception:
            failed += 1
            return None
        t = technical(b, market)
        yoy, ytd = grow.get(code, (0, 0))
        return dict(code=code, name=r["Name"], yoy=yoy, **t) if t and yoy > 0 and ytd > 0 and code not in bad else None

    found = [x for x in await asyncio.gather(*(one(r) for r in rows)) if x]
    return sorted(found, key=lambda x: -x["rs"])[:MAX_WATCH], failed


# ── 訊息各段 ──────────────────────────────────────────────────────────────────

def pct(x: float, n: int = 1) -> str:
    return f"{x * 100:+.{n}f}%"


def price(x: float) -> str:
    return f"{x:,.{2 if x < 50 else 1}f}".rstrip("0").rstrip(".") if x < 1000 else f"{x:,.0f}"


def md(d: str) -> str:
    return f"{int(d[5:7])}/{int(d[8:10])}"


def verdict(risk: dict | None) -> str:
    if not QUALIFIED_STRATEGIES:
        return "👉 今天不做新單\n原因：目前沒有策略通過驗證" + ("，大盤風險也高" if risk and risk["level"] == "高" else "")
    return "👉 合格策略：" + "、".join(QUALIFIED_STRATEGIES)


def risk_text(r: dict) -> str:
    icon = {"高": "🔴", "中": "🟡", "低": "🟢"}[r["level"]]
    return (f"{icon} 大盤風險：{r['level']}\n{md(r['d'])} 收 {r['close']:,.0f}（{pct(r['chg'])}），距一年高點 {pct(r['high'], 0)}\n"
            f"{'站上' if r['above60'] else '跌破'} 60 日線、{'站上' if r['above200'] else '跌破'} 200 日線")


def us_completed(bars: list[dict], now: datetime) -> list[dict]:
    """去掉紐約還沒收盤的當日線。"""
    ny = now.astimezone(ZoneInfo("America/New_York"))
    return bars if (ny.hour, ny.minute) >= (16, 30) else [b for b in bars if b["d"] < ny.date().isoformat()]


async def overnight_text(c) -> str:
    got, lost = [], []
    for sym, name in (("%5ESOX", "費半"), ("%5EIXIC", "那斯達克"), ("TSM", "台積電ADR")):
        try:
            b = us_completed(await index_bars(c, sym, "America/New_York", "1mo"), now_tpe())
            got.append((name, b[-1]["c"] / b[-2]["c"] - 1, b[-1]["d"]))
        except Exception as e:
            logger.warning(f"[judgement] {name}: {type(e).__name__}")
            lost.append(name)
    if not got:
        return "🌙 美股：抓不到資料"
    day = max(d for *_, d in got)
    s = f"🌙 美股（{md(day)} 收盤）\n" + "、".join(f"{n} {pct(x)}" + ("" if d == day else f"（{md(d)}）") for n, x, d in got)
    if lost:
        s += "\n抓不到：" + "、".join(lost)
    if (now_tpe().date() - date.fromisoformat(day)).days > 4:
        return s + "\n⚠️ 資料偏舊"
    sox = next((x for n, x, d in got if n == "費半" and d == day), 0)
    # 出處：docs/DAILY-JUDGEMENT.md「開盤追價的回測」
    if sox >= 0.01:
        s += "\n→ 可能開高。過去 802 次開盤買 0050、收盤賣，扣成本平均 -0.46%"
    elif sox <= -0.01:
        s += "\n→ 可能開低。過去 636 次開盤空 0050、收盤回補，扣成本平均 -0.41%"
    return s


async def holdings_text(c, uid: str) -> str:
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Portfolio
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Portfolio).where(Portfolio.user_id == uid))).scalars().all()
    if not rows:
        return ""
    got = []
    for p in rows[:10]:
        label = f"{p.stock_code} {p.stock_name or ''}".strip()
        try:
            b = adjusted(await bars_of(c, p.stock_code))
            last, line = b[-1]["c"], max(x["h"] for x in b[-20:]) - 3 * atr14(b)
            gain = f"，損益 {pct(last / p.cost_price - 1)}" if p.cost_price and p.cost_price > 0 else ""
            note = f"⚠️ 已在風險線 {price(line)} 之下（{pct(last / line - 1)}）" if last < line else f"風險線 {price(line)}（距離 {pct(line / last - 1)}）"
            got.append((b[-1]["d"], f"{label} {price(last)}{gain}", note))
        except Exception as e:
            logger.warning(f"[judgement] holding: {type(e).__name__}")
            got.append(("", f"{label}：抓不到價格", ""))
    day = max(d for d, *_ in got)
    out = ["💼 你的持股" + (f"（{md(day)} 收盤）" if day else "")]
    for d, head, note in got:
        out.append(head + (f"\n　{note}" if note else "") + (f"\n　⚠️ 這是 {md(d)} 的價格" if d and d != day else ""))
    if len(rows) > 10:
        out.append(f"（另有 {len(rows) - 10} 檔沒列）")
    return "\n".join(out)


def watch_text(ideas: list[dict], scan: dict | None = None) -> str:
    rows = [i for i in ideas if i["state"]["status"] in ("watch", "armed")]
    cover = f"今天掃描 {scan['checked']}/{UNIVERSE} 檔" if scan and "checked" in scan else ""
    if not rows:
        return "👀 模擬觀察股：目前沒有" + (f"（{cover}）" if cover else "")
    out = ["👀 模擬觀察股（不是買進建議）"]
    for i in rows:
        st = i["state"]
        hit = " ✅已站上，列入模擬" if st["status"] == "armed" else ""
        v = {k: price(i[k] * st.get("scale", 1)) for k in ("trigger", "stop", "t1", "t2")}
        out.append(f"{i['code']} {i['name']} {price(i['last'])}（{md(i['last_d'])}）{hit}\n　確認 {v['trigger']}｜停損 {v['stop']}｜停利 {v['t1']} / {v['t2']}")
    return "\n".join(out + ([f"名單會留到確認或滿 10 天；{cover}"] if cover else []))


def paper_text(ideas: list[dict]) -> str:
    s = paper_stats(ideas)
    t = f"🧪 模擬 {s['closed']}/{PAPER_GOAL} 筆，持有中 {s['open']}"
    if s["closed"]:
        t += f"\n勝率 {s['win'] * 100:.0f}%，平均每筆 {pct(s['avg'])}（已扣成本）"
        if s["pairs"]:
            t += f"\n同樣 {s['pairs']} 筆：策略 {pct(s['pair_avg'])}，0050 {pct(s['bench'])}"
    return t + "\n要滿 50 筆、平均賺錢，還要通過回測檢驗，才考慮真錢"


def parse_feed(xml: str) -> list[dict]:
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        v, t, p = (re.search(x, e, re.S) for x in (r"<yt:videoId>(.*?)</yt:videoId>", r"<title>(.*?)</title>", r"<published>(.*?)</published>"))
        if v and t and p:
            out.append(dict(id=v[1], title=" ".join(html.unescape(t[1]).split()), at=datetime.fromisoformat(p[1].replace("Z", "+00:00"))))
    return out


async def new_videos(c) -> tuple[list[dict], int, int]:
    """(新影片, 讀到的頻道數, 全部頻道數)"""
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Analyst
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Analyst.channel_id, Analyst.name).where(Analyst.is_active == True))).all()  # noqa: E712
    names = {cid: re.split(r"分析師|-", n or "")[0].strip() for cid, n in rows if cid}
    now = now_tpe()
    since = now - timedelta(hours=72 if now.weekday() == 0 else 24)
    ok, vids = 0, []
    for cid, name in names.items():
        try:
            r = await c.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": cid}, headers=UA)
            r.raise_for_status()
            feed = parse_feed(r.text)
            if not feed:
                raise RuntimeError("feed has no entries")
            ok += 1
            new = [v for v in feed if v["at"] >= since and "#short" not in v["title"].lower()]
            if new:
                vids.append({**max(new, key=lambda v: v["at"]), "name": name})
        except Exception as e:
            logger.warning(f"[judgement] feed {cid}: {type(e).__name__}")
    vids.sort(key=lambda v: v["at"], reverse=True)
    return vids, ok, len(names)


async def analysts_text(c) -> str:
    async def read_notes() -> dict:
        from .ai_council import load
        try:
            return (await asyncio.wait_for(asyncio.to_thread(load), 3))["videos"]
        except Exception as e:
            logger.warning(f"[judgement] video notes: {type(e).__name__}")
            return {}
    (vids, ok, total), notes = await asyncio.gather(new_videos(c), read_notes())      # 同時進行，不多等
    if not total:
        return ""
    if not ok:
        return "🎥 分析師影片：抓不到資料"
    part = "" if ok == total else f"（{total} 個頻道讀到 {ok} 個）"
    if not vids:
        return "🎥 分析師：沒有新影片" + part
    from .ai_council import _read
    out = []
    for v in vids[:5]:
        n = notes.get(v["id"])
        n = n if _read(n) else None
        out.append((f"・{v['name']}（{n['view']}{'，有招攬會員' if n['promotes'] else ''}）：{n['summary'] or v['title'][:42]}" if n
                    else f"・{v['name']}（沒讀內容，只有標題）：{v['title'][:42]}") + f"\n　youtu.be/{v['id']}")
    return "🎥 分析師新影片（準確度未驗證）" + part + "\n" + "\n".join(out)


async def news_text() -> str:
    from sqlalchemy import desc, select
    from ..models.database import AsyncSessionLocal
    from ..models.models import NewsArticle
    now = now_tpe().replace(tzinfo=None)
    since = now - timedelta(hours=66 if now.weekday() == 0 else 18)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(NewsArticle.title, NewsArticle.source).where(NewsArticle.published_at >= since)
                                 .order_by(desc(NewsArticle.published_at)).limit(600))).all()
    seen, out = set(), []
    for t, s in rows:
        if t not in seen and any(w in t for w in NEWS_WORDS):
            seen.add(t)
            out.append(f"・{t[:40]}（{s}）")
    return "📰 市場新聞\n" + "\n".join(out[:3]) if out else "📰 市場新聞：沒有抓到新的"


async def _part(name: str, coro) -> str:
    try:
        return await asyncio.wait_for(coro, 40)
    except Exception as e:
        logger.warning(f"[judgement] {name}: {type(e).__name__}: {e}")
        return f"⚠️ {name}：抓不到資料"


def _units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2      # LINE 用 UTF-16 算字數


def fit(parts: list[str], foot: str, limit: int = 4900) -> str:
    """太長就從後面整段拿掉，結尾的聲明一定留著。"""
    parts, dropped = [p for p in parts if p], False
    while True:
        text = "\n\n".join(parts + (["（內容太長，後面幾段沒列出）"] if dropped else []) + [foot])
        if _units(text) <= limit:
            return text
        if len(parts) == 1:
            return parts[0][:(limit - _units(foot) - 4) // 2] + "…\n\n" + foot
        parts.pop()
        dropped = True


async def talk_text() -> str:
    from .ai_council import council_text
    return await asyncio.wait_for(asyncio.to_thread(council_text), 3)


async def build_message(uid: str, notice: str = "") -> str:
    now = now_tpe()
    try:
        paper, broken = load_paper(), ""
    except RuntimeError:
        paper, broken = {"scan": {}, "ideas": []}, "⚠️ 模擬帳戶的檔案壞了，已停止更新，要人工處理"
    scan, ideas = paper["scan"], paper["ideas"]
    fresh = str(scan.get("made", ""))[:10] == now.date().isoformat()
    risk = scan.get("market")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        night, hold, tube, news, talk = await asyncio.gather(
            _part("美股", overnight_text(c)), _part("持股", holdings_text(c, uid)),
            _part("分析師影片", analysts_text(c)), _part("新聞", news_text()),
            _part("AI 討論", talk_text()))
    warn = broken
    if risk and not fresh:
        warn = f"⚠️ 今天的掃描沒有成功，以下是 {md(risk['d'])} 收盤的資料"
    elif scan.get("missing"):
        warn = "⚠️ 沒更新到：" + "、".join(scan["missing"][:8])
    return fit([notice, f"📅 {now.month}/{now.day} 今日判斷\n{verdict(risk)}", warn,
                risk_text(risk) if risk else "⚠️ 大盤：今天還沒有資料", talk, night, hold,
                "" if broken else watch_text(ideas, scan), "" if broken else paper_text(ideas), tube, news],
               "研究資訊，不是投資建議，不保證獲利")


def closing_tag(new: dict) -> str:
    """收盤後的狀態，跟明早模擬帳戶用同一套重播，兩邊不會講不一樣的話。"""
    s = new["status"]
    if new.get("gap"):
        return "日線缺天，先不更新"
    return {"watch": "還沒站上確認價", "armed": "✅ 站上確認價，下個交易日開盤列入模擬", "expired": "10 天沒站上，移出名單",
            "void": "資料晚到，這筆作廢", "skipped": f"模擬沒買到（{new.get('why', '')}）"}.get(s) or (
            f"模擬持有 {pct(new['ret'])}" if s == "open" else f"模擬出場 {pct(new['ret'])}")


async def closing_lines() -> str:
    """收盤總結裡的觀察股一段。"""
    ideas = [i for i in load_paper()["ideas"] if i["state"]["status"] in ACTIVE]
    if not ideas:
        return ""
    out, today = [], now_tpe().date().isoformat()
    async with httpx.AsyncClient(timeout=20) as c:
        cal, bench = await closed_days(c), []
        try:
            bench = await bars_of(c, "0050")
        except Exception as e:
            logger.warning(f"[judgement] 0050: {type(e).__name__}")
        market = completed(await index_bars(c, "%5ETWII", "Asia/Taipei"), now_tpe())
        for i in ideas:
            try:
                bars = await bars_of(c, i["code"])
                if bars[-1]["d"] != today:
                    raise RuntimeError("no bar for today")
                out.append(f"{i['code']} {i['name']} {price(bars[-1]['c'])}：{closing_tag(replay(i, bars, session_list(i['d'], today, cal, market, bench)))}")
            except Exception as e:
                logger.warning(f"[judgement] close {i['code']}: {type(e).__name__}")
                out.append(f"{i['code']} {i['name']}：抓不到今天收盤")
    return "👀 模擬觀察股（不是買進建議）\n" + "\n".join(out)


# ── 排程入口 ──────────────────────────────────────────────────────────────────

_job_lock = asyncio.Lock()


async def morning_scan_job(tries: int = 3) -> None:
    async with httpx.AsyncClient(timeout=20) as c:
        if await is_trading_day(c, now_tpe().date()) is False:
            return
    for k in range(tries):
        try:
            async with _job_lock:          # 排程與重啟補跑共用：已經有完整結果就不重掃
                if done_today(load_paper()["scan"]):
                    return
                missing = (await run_scan())["missing"]
            if not missing:
                return
            logger.warning(f"[judgement] scan attempt {k + 1} incomplete: {missing}")
        except Exception as e:
            logger.error(f"[judgement] scan attempt {k + 1} failed: {type(e).__name__}: {e}")
        if k < tries - 1:
            await asyncio.sleep(300)


async def _wait_for_scan(seconds: float = 180) -> None:
    """推播前等正在跑的掃描，最多三分鐘。"""
    try:
        await asyncio.wait_for(_job_lock.acquire(), seconds)
        _job_lock.release()
    except asyncio.TimeoutError:
        logger.warning("[judgement] scan still running, push with what we have")


def catch_up_steps(now: datetime, scanned: bool) -> tuple[bool, bool]:
    """(要補掃描, 要補推播)。重啟跨過 07:40 或 08:45 時用；推播只補到 12:00。"""
    t = (now.hour, now.minute)
    return (7, 40) <= t < (13, 0) and not scanned, (8, 45) <= t < (12, 0)


async def catch_up() -> None:
    """服務啟動後跑一次。已經送過的人不會重複收到。"""
    now = now_tpe()
    try:
        scanned = done_today(load_paper()["scan"])
    except RuntimeError:
        scanned = True
    scan, push = catch_up_steps(now, scanned)
    if now.weekday() < 5 and scan:
        await morning_scan_job(1 if push else 3)
    if now.weekday() < 5 and push:
        await push_all()
    elif now.weekday() < 5 and (7, 40) <= (now.hour, now.minute):
        from .ai_council import run_daily
        await run_daily()                  # 08:40 以後自己會跳過


_push_lock = asyncio.Lock()


async def _already_sent(uid: str, day: str) -> bool:
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import PushLog
    async with AsyncSessionLocal() as db:
        q = select(PushLog.id).where(PushLog.user_id == uid, PushLog.message_type == "daily_judgement", PushLog.period_key == day)
        return (await db.execute(q)).first() is not None


async def _record_sent(uid: str, day: str) -> None:
    from sqlalchemy.exc import IntegrityError
    from ..models.database import AsyncSessionLocal
    from ..models.models import PushLog
    from .push_dedup import _hash
    async with AsyncSessionLocal() as db:
        db.add(PushLog(user_id=uid, message_type="daily_judgement", content_hash=_hash("once"), period_key=day))
        try:
            await db.commit()
        except IntegrityError:
            pass                           # 已經有紀錄


async def push_all() -> int:
    """08:45 推播。休市日與安靜模式不發。LINE 收下之後才記錄，所以失敗可以補送；重複的由 LINE 重試鍵擋掉。"""
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Subscriber
    from .line_push import push_line_messages
    from .notify_config import is_quiet_mode
    if is_quiet_mode():
        logger.info("[judgement] quiet mode, skipped")
        return 0
    await _wait_for_scan()
    async with _push_lock:
        day = now_tpe().date()
        async with httpx.AsyncClient(timeout=20) as c:
            is_open = await is_trading_day(c, day)
        if is_open is False:
            logger.info("[judgement] market closed today, skipped")
            return 0
        async with AsyncSessionLocal() as db:
            uids = (await db.execute(select(Subscriber.line_user_id).where(Subscriber.subscribed_morning == True))).scalars().all()  # noqa: E712
        qr = {"items": [{"type": "action", "action": {"type": "message", "label": a, "text": b}}
                        for a, b in (("📅 今日判斷", "/daily"), ("💼 庫存", "/p"), ("📈 大盤", "/market"))]}
        sent, failed, unrecorded, started = 0, 0, 0, time.monotonic()
        for uid in uids:
            if await _already_sent(uid, day.isoformat()):
                continue
            text = await build_message(uid, "⚠️ 還沒有今年的休市表，無法確認今天有沒有開盤" if is_open is None else "")
            key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"daily-judgement:{uid}:{day}"))
            if await push_line_messages(uid, [{"type": "text", "text": text, "quickReply": qr}], context="daily_judgement", retry_key=key):
                sent += 1
                try:
                    await _record_sent(uid, day.isoformat())
                except Exception as e:
                    logger.error(f"[judgement] sent but not recorded: {type(e).__name__}: {e}")
                    unrecorded += 1
            else:
                failed += 1
        logger.info(f"[judgement] pushed {sent}/{len(uids)} in {time.monotonic() - started:.0f}s")
        if failed or unrecorded:
            raise RuntimeError(f"daily message: {failed} of {len(uids)} not accepted by LINE, {unrecorded} sent but not recorded")
        return sent

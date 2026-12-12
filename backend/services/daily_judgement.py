"""每日判斷 — 07:40 掃描、08:45 推播、15:00 收盤更新。

原則（docs/DAILY-JUDGEMENT.md）：
- 沒有通過驗證的策略就寫「今天不做新單」，觀察名單不是買進建議。
- 每一段資料抓不到就明說，不補假資料。
- 模擬帳戶的規則在建立當下凍結，之後只用真實日線重播，不回頭改。
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from loguru import logger

from ..utils.data_dir import data_file, read_json, write_json

TPE = ZoneInfo("Asia/Taipei")
OPENAPI = "https://openapi.twse.com.tw/v1"
UA = {"User-Agent": "Mozilla/5.0"}
SCAN_FILE, PAPER_FILE = "daily_scan.json", "paper_account.json"

# 通過完整驗證（含 >=50 筆紙上前瞻）的策略才可以加進來。2026-12-13 的 8 項測試全部未通過。
QUALIFIED_STRATEGIES: tuple[str, ...] = ()

UNIVERSE, MAX_WATCH, MAX_ATR = 170, 5, 0.08
COST = 0.00785                       # 手續費 0.1425%x2 + 證交稅 0.3% + 滑價 0.1%x2
PENDING_DAYS, HOLD_DAYS, PAPER_GOAL = 10, 40, 50
# 開放 API 在年底只給下一年度，本年剩下的休市日寫在這裡
EXTRA_HOLIDAYS = {"2026-12-25"}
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
    out: dict[str, dict] = {}
    for i, t in enumerate(d.get("timestamp") or []):
        row = [q[k][i] for k in ("open", "high", "low", "close")]
        if any(v is None or v <= 0 for v in row) or adj[i] is None:
            continue
        ds = datetime.fromtimestamp(t, ZoneInfo(tz)).date().isoformat()
        out[ds] = dict(d=ds, o=row[0], h=row[1], l=row[2], c=row[3], v=q["volume"][i] or 0, f=adj[i] / row[3])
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
                                       params={"range": "1y", "interval": "1d"}))
            if b:
                return completed(b, now_tpe())
        except Exception as e:
            err = e
    raise RuntimeError(f"no price history for {code}: {err}")


async def index_bars(c: httpx.AsyncClient, symbol: str, tz: str, rng: str = "2y") -> list[dict]:
    return parse_bars(await _json(c, f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                                  params={"range": rng, "interval": "1d"}), tz)


async def is_trading_day(c: httpx.AsyncClient, d: date) -> bool:
    if d.weekday() >= 5 or d.isoformat() in EXTRA_HOLIDAYS:
        return False
    try:
        roc = f"{d.year - 1911}{d:%m%d}"
        for r in await _json(c, f"{OPENAPI}/holidaySchedule/holidaySchedule"):
            if r.get("Date") == roc:
                return "交易日" in r.get("Name", "")
    except Exception as e:
        logger.warning(f"[judgement] holiday list unavailable, assume open: {type(e).__name__}")
    return True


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


def limit_up_open(prev_close: float, o: float) -> bool:
    return o >= prev_close * 1.095


def replay(idea: dict, bars: list[dict]) -> dict:
    """由凍結的價位重播真實日線。收盤站上確認價 → 隔日開盤模擬買進；停損優先於停利（保守）。"""
    base = next((b["c"] for b in bars if b["d"] == idea["d"]), None)
    if base and abs(base / idea["close"] - 1) > 0.01:   # 股票分割後 Yahoo 會重編歷史價，凍結價位跟著換算
        idea = {**idea, **{k: idea[k] * base / idea["close"] for k in ("trigger", "stop", "t1", "t2")}}
    after = [b for b in bars if b["d"] > idea["d"]]
    prev = [b for b in bars if b["d"] <= idea["d"]][-1:]
    entry = None
    for k, b in enumerate(after[:PENDING_DAYS]):
        if b["c"] >= idea["trigger"]:
            entry = k + 1
            break
    if entry is None:
        return {"status": "expired" if len(after) >= PENDING_DAYS else "watch"}
    if entry >= len(after):
        return {"status": "armed"}
    first, before = after[entry], after[entry - 1] if entry else prev[0]
    if limit_up_open(before["c"], first["o"]):
        return {"status": "skipped", "why": "漲停買不到"}
    if first["o"] <= idea["stop"] or first["o"] >= idea["t2"]:
        return {"status": "skipped", "why": "開盤跳空超出範圍"}
    e, stop = first["o"], idea["stop"]
    res = {"entry": e, "entry_d": first["d"]}
    for k, b in enumerate(after[entry:]):
        p = before if k == 0 else after[entry + k - 1]
        locked = b["h"] == b["l"] and b["c"] <= p["c"] * 0.905
        out = None
        if b["l"] <= stop and not locked:
            out = stop if k == 0 else min(stop, b["o"])
        elif b["h"] >= idea["t2"]:
            out = idea["t2"] if k == 0 else max(idea["t2"], b["o"])
        elif k == HOLD_DAYS - 1:
            out = b["c"]
        if out is not None:
            return {**res, "status": "closed", "exit": out, "exit_d": b["d"], "ret": out / e - 1 - COST}
        if b["h"] >= idea["t1"]:
            stop = max(stop, e)
    return {**res, "status": "open", "stop_now": stop, "ret": after[-1]["c"] / e - 1 - COST}


def benchmark(bars: list[dict], d0: str, d1: str) -> float | None:
    x = {b["d"]: b for b in bars}
    if d0 not in x or d1 not in x:
        return None
    return (x[d1]["c"] * x[d1]["f"]) / (x[d0]["o"] * x[d0]["f"]) - 1


def paper_stats(ideas: list[dict]) -> dict:
    done = [i for i in ideas if i["state"]["status"] == "closed"]
    both = [i for i in done if i["state"].get("bench") is not None]
    r = [i["state"]["ret"] for i in done]
    return dict(closed=len(done), open=sum(i["state"]["status"] == "open" for i in ideas),
                win=sum(x > 0 for x in r) / len(r) if r else 0, avg=_mean(r) if r else 0,
                bench=_mean([i["state"]["bench"] for i in both]) if both else None)


# ── 早上掃描 ──────────────────────────────────────────────────────────────────

_scan_lock = asyncio.Lock()


async def run_scan() -> dict:
    """更新觀察名單與模擬帳戶，結果寫入資料夾。大盤資料拿不到就丟例外，不寫入半套結果。"""
    async with _scan_lock, httpx.AsyncClient(timeout=25) as c:
        now = now_tpe()
        market = completed(await index_bars(c, "%5ETWII", "Asia/Taipei"), now)
        if len(market) < 200:
            raise RuntimeError("market history too short")
        scan: dict = {"made": now.isoformat(timespec="minutes"), "market": market_risk(market), "missing": []}
        session = market[-1]["d"]
        paper = read_json(data_file(PAPER_FILE), {"ideas": []})
        ideas = paper["ideas"]
        active = {"watch", "armed", "open"}

        bench = None
        try:
            bench = await bars_of(c, "0050")
        except Exception as e:
            logger.warning(f"[judgement] 0050: {type(e).__name__}")
        for it in ideas:
            st = it["state"]
            if st["status"] == "closed" and st.get("bench") is None and bench:
                st["bench"] = benchmark(bench, st["entry_d"], st["exit_d"])
            if st["status"] not in active:
                continue
            try:
                b = await bars_of(c, it["code"])
                if not b or b[0]["d"] > it["d"]:
                    raise RuntimeError("history does not cover the idea")
                it["state"] = st = replay(it, b)
                it["last"] = b[-1]["c"]
                it["last_d"] = b[-1]["d"]
                if st["status"] == "closed" and bench:
                    st["bench"] = benchmark(bench, st["entry_d"], st["exit_d"])
            except Exception as e:
                logger.warning(f"[judgement] paper {it['code']}: {type(e).__name__}")
                scan["missing"].append(it["code"])

        try:
            found, failed = await _candidates(c, market, session)
            scan["checked"], scan["failed"] = UNIVERSE - failed, failed
            if failed > UNIVERSE * 0.2:
                scan["missing"].append("選股掃描（資料不足，今天不新增）")
                found = []
        except Exception as e:
            logger.error(f"[judgement] screen failed: {type(e).__name__}: {e}")
            scan["missing"].append("選股掃描")
            found = []
        have = {i["code"] for i in ideas if i["state"]["status"] in active}
        for f in found:
            if len([i for i in ideas if i["state"]["status"] in ("watch", "armed")]) >= MAX_WATCH:
                break
            if f["code"] not in have:
                ideas.append({**f, "d": session, "last": f["close"], "last_d": session, "state": {"status": "watch"}})
                have.add(f["code"])
        write_json(data_file(PAPER_FILE), paper)
        write_json(data_file(SCAN_FILE), scan)
        logger.info(f"[judgement] scan {session}: {len(found)} candidates, {len(ideas)} ideas")
        return scan


async def _candidates(c, market, session) -> tuple[list[dict], int]:
    day, rev, punish = await asyncio.gather(
        _json(c, f"{OPENAPI}/exchangeReport/STOCK_DAY_ALL"),
        _json(c, f"{OPENAPI}/opendata/t187ap05_L"),
        _json(c, f"{OPENAPI}/announcement/punish"))
    grow = {r["公司代號"]: (num(r.get("營業收入-去年同月增減(%)")), num(r.get("累計營業收入-前期比較增減(%)"))) for r in rev}
    bad = {str(r.get("Code", "")) for r in punish}
    rows = [r for r in day if re.fullmatch(r"[1-9]\d{3}", r.get("Code", "")) and num(r.get("ClosingPrice")) > 0]
    rows = sorted(rows, key=lambda r: -num(r["TradeValue"]))[:UNIVERSE]
    if len(rows) < UNIVERSE:
        raise RuntimeError("daily list incomplete")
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
    return f"{x:,.1f}".rstrip("0").rstrip(".") if x < 1000 else f"{x:,.0f}"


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


async def overnight_text(c) -> str:
    got = []
    for sym, name in (("%5ESOX", "費半"), ("%5EIXIC", "那斯達克"), ("TSM", "台積電ADR")):
        try:
            b = await index_bars(c, sym, "America/New_York", "1mo")
            got.append((name, b[-1]["c"] / b[-2]["c"] - 1, b[-1]["d"]))
        except Exception as e:
            logger.warning(f"[judgement] {name}: {type(e).__name__}")
    if not got:
        return "🌙 美股：抓不到資料"
    s = f"🌙 美股（{md(got[0][2])}）\n" + "、".join(f"{n} {pct(x)}" for n, x, _ in got)
    sox = next((x for n, x, _ in got if n == "費半"), 0)
    if sox >= 0.01:
        s += "\n→ 可能開高，不追開盤（過去追開盤扣成本是賠的）"
    elif sox <= -0.01:
        s += "\n→ 可能開低，不追空（過去開盤放空扣成本也是賠的）"
    return s


async def holdings_text(c, uid: str) -> str:
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Portfolio
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Portfolio).where(Portfolio.user_id == uid))).scalars().all()
    if not rows:
        return ""
    out = ["💼 你的持股"]
    for p in rows[:10]:
        label = f"{p.stock_code} {p.stock_name or ''}".strip()
        try:
            b = adjusted(await bars_of(c, p.stock_code))
            last, line = b[-1]["c"], max(x["h"] for x in b[-20:]) - 3 * atr14(b)
            gain = f"，損益 {pct(last / p.cost_price - 1)}" if p.cost_price and p.cost_price > 0 else ""
            note = f"⚠️ 已跌破風險線 {price(line)}，先檢查要不要減碼" if last < line else f"風險線 {price(line)}，收盤跌破再檢查"
            out.append(f"{label} {price(last)}{gain}\n　{note}")
        except Exception as e:
            logger.warning(f"[judgement] holding: {type(e).__name__}")
            out.append(f"{label}：抓不到價格")
    return "\n".join(out)


def watch_text(ideas: list[dict]) -> str:
    rows = [i for i in ideas if i["state"]["status"] in ("watch", "armed")]
    if not rows:
        return "👀 觀察股：目前沒有"
    out = ["👀 觀察股（不是買進建議）"]
    for i in rows:
        hit = " ✅已站上，列入模擬" if i["state"]["status"] == "armed" else ""
        out.append(f"{i['code']} {i['name']} {price(i['last'])}{hit}\n　確認 {price(i['trigger'])}｜停損 {price(i['stop'])}｜停利 {price(i['t1'])} / {price(i['t2'])}")
    return "\n".join(out)


def paper_text(ideas: list[dict]) -> str:
    s = paper_stats(ideas)
    t = f"🧪 模擬帳戶 {s['closed']}/{PAPER_GOAL} 筆，持有中 {s['open']}"
    if s["closed"]:
        t += f"\n勝率 {s['win'] * 100:.0f}%，平均每筆 {pct(s['avg'])}" + (f"，同期 0050 {pct(s['bench'])}" if s["bench"] is not None else "")
    return t + "\n滿 50 筆而且賺錢，才考慮真錢"


def parse_feed(xml: str) -> list[dict]:
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        v, t, p = (re.search(x, e, re.S) for x in (r"<yt:videoId>(.*?)</yt:videoId>", r"<title>(.*?)</title>", r"<published>(.*?)</published>"))
        if v and t and p:
            out.append(dict(id=v[1], title=" ".join(html.unescape(t[1]).split()), at=datetime.fromisoformat(p[1].replace("Z", "+00:00"))))
    return out


async def analysts_text(c) -> str:
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Analyst
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Analyst.channel_id, Analyst.name).where(Analyst.is_active == True))).all()  # noqa: E712
    names = {cid: re.split(r"分析師|-", n or "")[0].strip() for cid, n in rows if cid}
    if not names:
        return ""
    now = now_tpe()
    since = now - timedelta(hours=72 if now.weekday() == 0 else 24)
    ok, vids = 0, []
    for cid, name in names.items():
        try:
            r = await c.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": cid}, headers=UA)
            r.raise_for_status()
            ok += 1
            new = [v for v in parse_feed(r.text) if v["at"] >= since and "#short" not in v["title"].lower()]
            if new:
                vids.append({**max(new, key=lambda v: v["at"]), "name": name})
        except Exception as e:
            logger.warning(f"[judgement] feed {cid}: {type(e).__name__}")
    if not ok:
        return "🎥 分析師影片：抓不到資料"
    if not vids:
        return "🎥 分析師：沒有新影片"
    vids.sort(key=lambda v: v["at"], reverse=True)
    return "🎥 分析師新影片（只列標題，準確度未驗證）\n" + "\n".join(f"・{v['name']}：{v['title'][:42]}\n　youtu.be/{v['id']}" for v in vids[:4])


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


async def build_message(uid: str) -> str:
    now = now_tpe()
    scan = read_json(data_file(SCAN_FILE), {})
    ideas = read_json(data_file(PAPER_FILE), {"ideas": []})["ideas"]
    fresh = str(scan.get("made", ""))[:10] == now.date().isoformat()
    risk = scan.get("market")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        night, hold, tube, news = await asyncio.gather(
            _part("美股", overnight_text(c)), _part("持股", holdings_text(c, uid)),
            _part("分析師影片", analysts_text(c)), _part("新聞", news_text()))
    parts = [f"📅 {now.month}/{now.day} 今日判斷\n{verdict(risk)}"]
    parts.append(risk_text(risk) if risk else "⚠️ 大盤：今天還沒有資料")
    if risk and not fresh:
        parts.append(f"⚠️ 今天的掃描沒有成功，以下是 {md(risk['d'])} 收盤的資料")
    parts += [night, hold, watch_text(ideas), paper_text(ideas), tube, news]
    if scan.get("missing"):
        parts.append("⚠️ 沒更新到：" + "、".join(scan["missing"]))
    parts.append("研究資訊，不是投資建議，不保證獲利")
    return "\n\n".join(p for p in parts if p)[:4900]


async def closing_lines() -> str:
    """收盤總結裡的觀察股一段：今天收盤有沒有站上確認價。"""
    ideas = [i for i in read_json(data_file(PAPER_FILE), {"ideas": []})["ideas"] if i["state"]["status"] in ("watch", "armed", "open")]
    if not ideas:
        return ""
    out, today = [], now_tpe().date().isoformat()
    async with httpx.AsyncClient(timeout=20) as c:
        for i in ideas:
            try:
                b = (await bars_of(c, i["code"]))[-1]
                if b["d"] != today:
                    raise RuntimeError("no bar for today")
                st = i["state"]
                if st["status"] == "open":
                    tag = "模擬持有，碰到停損" if b["l"] <= st["stop_now"] else "模擬持有"
                else:
                    tag = "✅ 站上確認價，明天開盤列入模擬" if st["status"] == "watch" and b["c"] >= i["trigger"] else "還沒站上確認價" if st["status"] == "watch" else "今天開盤列入模擬"
                out.append(f"{i['code']} {i['name']} {price(b['c'])}：{tag}")
            except Exception:
                out.append(f"{i['code']} {i['name']}：抓不到今天收盤")
    return "👀 觀察股（不是買進建議）\n" + "\n".join(out)


# ── 排程入口 ──────────────────────────────────────────────────────────────────

async def morning_scan_job() -> None:
    async with httpx.AsyncClient(timeout=20) as c:
        if not await is_trading_day(c, now_tpe().date()):
            return
    for k in range(3):
        try:
            await run_scan()
            return
        except Exception as e:
            logger.error(f"[judgement] scan attempt {k + 1} failed: {type(e).__name__}: {e}")
            if k < 2:
                await asyncio.sleep(300)


async def push_all() -> int:
    """08:45 推播。休市日與安靜模式不發；同一天對同一人只發一次。回傳成功人數。"""
    from sqlalchemy import select
    from ..models.database import AsyncSessionLocal
    from ..models.models import Subscriber
    from .line_push import push_line_messages
    from .notify_config import is_quiet_mode
    from .push_dedup import check_and_record
    if is_quiet_mode():
        logger.info("[judgement] quiet mode, skipped")
        return 0
    async with httpx.AsyncClient(timeout=20) as c:
        if not await is_trading_day(c, now_tpe().date()):
            logger.info("[judgement] market closed today, skipped")
            return 0
    async with AsyncSessionLocal() as db:
        subs = (await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))).scalars().all()  # noqa: E712
    qr = {"items": [{"type": "action", "action": {"type": "message", "label": a, "text": b}}
                    for a, b in (("📅 今日判斷", "/daily"), ("💼 庫存", "/p"), ("📈 大盤", "/market"))]}
    sent, started = 0, time.monotonic()
    for s in subs:
        text = await build_message(s.line_user_id)
        if not await check_and_record(s.line_user_id, "daily_judgement", "once"):
            continue
        sent += bool(await push_line_messages(s.line_user_id, [{"type": "text", "text": text, "quickReply": qr}], context="daily_judgement"))
    logger.info(f"[judgement] pushed {sent}/{len(subs)} in {time.monotonic() - started:.0f}s")
    return sent

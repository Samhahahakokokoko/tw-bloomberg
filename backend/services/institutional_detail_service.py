"""Institutional Detail Service — 盤後法人明細（外資/投信/自營）"""
from __future__ import annotations

import time
from loguru import logger
import asyncio
from ..utils.source_policy import no_data, real_only

_cache: dict = {}
_cache_ts: dict = {}
_TTL = 1800  # 30 min


async def get_institutional_detail() -> dict:
    key = "inst_detail"
    now = time.time()
    if key in _cache and now - _cache_ts.get(key, 0) < _TTL:
        return _cache[key]
    result = await real_only(_fetch_inst_detail(), "三大法人明細")
    _cache[key] = result
    _cache_ts[key] = now
    return result


async def _fetch_inst_detail() -> dict:
    import asyncio
    foreign_task = _get_foreign_detail()
    trust_task   = _get_trust_detail()
    dealer_task  = _get_dealer_summary()

    foreign, trust, dealer = await asyncio.gather(
        foreign_task, trust_task, dealer_task, return_exceptions=True
    )
    foreign = foreign if isinstance(foreign, dict) else {}
    trust   = trust   if isinstance(trust, dict)   else {}
    dealer  = dealer  if isinstance(dealer, dict)  else {}

    verdict = _gen_verdict(foreign, trust, dealer)

    return {
        "foreign": foreign,
        "trust":   trust,
        "dealer":  dealer,
        "verdict": verdict,
        "date":    time.strftime("%Y-%m-%d"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M"),
    }


async def _get_foreign_detail() -> dict:
    try:
        import httpx
        url = "https://www.twse.com.tw/rwd/zh/fund/TWT38U"
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"}) as cl:
            r = await cl.get(url, params={"response": "json"})
        js   = r.json()
        data = js.get("data", [])
        if not data:
            return _fallback_foreign()

        buy_list  = []
        sell_list = []
        for row in data:
            if len(row) < 6:
                continue
            try:
                code   = str(row[1]).strip()   # row[0]=序號(space), row[1]=code
                name   = str(row[2]).strip()   # row[2]=name
                net    = int(str(row[5]).replace(",", "").replace("+", "")) // 1000  # 股→張
                entry  = {"code": code, "name": name, "net": net}
                if net > 0:
                    buy_list.append(entry)
                elif net < 0:
                    sell_list.append(entry)
            except Exception as e:
                continue

        buy_list.sort( key=lambda x: x["net"], reverse=True)
        sell_list.sort(key=lambda x: x["net"])
        total_net = sum(e["net"] for e in buy_list + sell_list)

        return {
            "buy_top5":  buy_list[:5],
            "sell_top5": sell_list[:5],
            "total_net": total_net,
        }
    except Exception as e:
        logger.debug(f"[inst_detail] foreign: {e}")
        return _fallback_foreign()


def _fallback_foreign() -> dict:
    no_data("三大法人明細")


async def _get_trust_detail() -> dict:
    try:
        import httpx
        url = "https://www.twse.com.tw/rwd/zh/fund/TWT43U"
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"}) as cl:
            r = await cl.get(url, params={"response": "json"})
        js   = r.json()
        data = js.get("data", [])
        buy_list = []; sell_list = []
        for row in data:
            if len(row) < 6:
                continue
            try:
                net = int(str(row[5]).replace(",", "").replace("+", "")) // 1000  # 股→張
                entry = {"code": str(row[1]).strip(), "name": str(row[2]).strip(), "net": net}
                if net > 0:   buy_list.append(entry)
                elif net < 0: sell_list.append(entry)
            except Exception as e:
                continue
        buy_list.sort(key=lambda x: x["net"], reverse=True)
        sell_list.sort(key=lambda x: x["net"])
        return {"buy_top5": buy_list[:5], "sell_top5": sell_list[:5],
                "total_net": sum(e["net"] for e in buy_list + sell_list)}
    except Exception as e:
        logger.debug(f"[inst_detail] trust: {e}")
        return _fallback_trust()


def _fallback_trust() -> dict:
    no_data("三大法人明細")


async def _get_dealer_summary() -> dict:
    try:
        import httpx
        url = "https://www.twse.com.tw/rwd/zh/fund/TWT44U"
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"}) as cl:
            r = await cl.get(url, params={"response": "json"})
        js   = r.json()
        data = js.get("data", [])
        total_net = 0
        for row in data:
            if len(row) >= 6:
                try:
                    total_net += int(str(row[5]).replace(",", "").replace("+", "")) // 1000  # 股→張
                except Exception as e:
                    pass
        return {"total_net": total_net, "direction": "買超" if total_net > 0 else "賣超"}
    except Exception as e:
        logger.debug(f"[inst_detail] dealer: {e}")
        no_data("自營商買賣超")


def _gen_verdict(foreign: dict, trust: dict, dealer: dict) -> str:
    parts = []
    fn = foreign.get("total_net", 0)
    tn = trust.get("total_net", 0)
    dn = dealer.get("total_net", 0)
    total = fn + tn + dn

    if fn > 10000:
        parts.append(f"外資大幅買超 {fn:,} 張，外資多頭信號明顯")
    elif fn < -10000:
        parts.append(f"外資大幅賣超 {abs(fn):,} 張，注意外資撤退")
    else:
        dir_ = "買超" if fn > 0 else "賣超"
        parts.append(f"外資小幅{dir_} {abs(fn):,} 張")

    if tn > 3000:
        parts.append(f"投信買超 {tn:,} 張，護盤意味濃")
    elif tn < -3000:
        parts.append(f"投信賣超 {abs(tn):,} 張，謹慎")

    dn_dir = dealer.get("direction", "")
    parts.append(f"自營商{dn_dir} {abs(dn):,} 張")

    if total > 20000:
        parts.append("三大法人合計大幅買超，籌碼面偏多")
    elif total < -20000:
        parts.append("三大法人合計大幅賣超，籌碼面偏空")

    return "；".join(parts)


def format_institutional_detail_report(data: dict) -> str:
    if not data or data.get("error"):
        return f"❌ {data.get('error', '無法取得法人明細')}"

    f  = data["foreign"]; tr = data["trust"]; dl = data["dealer"]
    verdict = data["verdict"]; date = data["date"]; ts = data["updated_at"]

    def _rows(items, icon):
        lines = []
        for e in items[:5]:
            net  = e["net"]
            sign = "+" if net > 0 else ""
            lines.append(f"  {icon}[{e['code']}]{e.get('name','')[:8]:<10} {sign}{net:,}張")
        return lines

    fn  = f.get("total_net",  0)
    tn  = tr.get("total_net", 0)
    dn  = dl.get("total_net", 0)

    fn_icon  = "▲" if fn > 0 else "▼"
    tn_icon  = "▲" if tn > 0 else "▼"
    dn_icon  = "▲" if dn > 0 else "▼"
    tot_icon = "▲" if (fn+tn+dn) > 0 else "▼"

    lines = [
        f"🏦 盤後法人明細  {date}",
        "─" * 32, "",
        "📋 三大法人合計",
        f"  外資：{fn_icon}{abs(fn):>8,} 張",
        f"  投信：{tn_icon}{abs(tn):>8,} 張",
        f"  自營：{dn_icon}{abs(dn):>8,} 張",
        f"  合計：{tot_icon}{abs(fn+tn+dn):>8,} 張",
        "",
        "🌐 外資買超 TOP 5",
    ]
    lines.extend(_rows(f.get("buy_top5",  []), ""))
    lines += ["", "🌐 外資賣超 TOP 5"]
    lines.extend(_rows(f.get("sell_top5", []), ""))
    lines += ["", "💼 投信買超 TOP 5"]
    lines.extend(_rows(tr.get("buy_top5", []), ""))
    lines += ["", "💼 投信賣超 TOP 5"]
    lines.extend(_rows(tr.get("sell_top5",[]), ""))
    lines += [
        "",
        "─" * 28,
        "🤖 AI 研判",
        verdict,
        "",
        f"更新：{ts}",
    ]
    return "\n".join(lines)


async def push_daily_institutional() -> bool:
    """每日 15:30 推播法人明細"""
    import os
    try:
        from .line_push import push_line_messages
        admin_uid = os.getenv("ADMIN_LINE_UID", "")
        if not admin_uid:
            logger.warning("[inst_detail] ADMIN_LINE_UID not set, skip push")
            return False
        data   = await get_institutional_detail()
        report = format_institutional_detail_report(data)
        ok = await push_line_messages(admin_uid, [{"type": "text", "text": report[:3500]}], context="inst_detail.daily")
        if ok:
            logger.info("[inst_detail] pushed daily institutional detail")
        return ok
    except Exception as e:
        logger.error(f"[inst_detail] push error: {e}")
        return False

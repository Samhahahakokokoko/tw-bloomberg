"""AI 日報交易建議服務

每日 19:30 產生結構化操作建議：
  市場狀態：多頭/空頭/盤整
  買進：XXX（原因）
  觀察：XXX
  避免：XXX

個股分析 /ai {code}：
  趨勢分析 + 籌碼動向 + 具體操作建議
"""
from __future__ import annotations
from datetime import date
from loguru import logger
from ..models.database import settings
from ..utils.credit_guard import is_exhausted as _credit_exhausted, mark_exhausted as _mark_credit_exhausted


# ── 日報格式化 ────────────────────────────────────────────────────────────────

async def generate_daily_trading_advice() -> str:
    """
    組合每日 AI 交易建議，格式：
    市場狀態：...
    買進：... （原因）
    觀察：...
    避免：...
    """
    from .screener_engine import get_top_scores, run_screener, ScreenerFilter

    # 1. 偵測市場盤態
    regime_info = await _get_regime()
    regime      = regime_info.get("current", "unknown")
    regime_label= {"bull": "多頭 📈", "bear": "空頭 📉", "sideways": "盤整 ↔️"}.get(regime, "未知")

    # 2. 取今日高分股 — 優先從 stock_scores DB（僅用今日資料）
    #    今日無資料時 fallback 到即時 TWSE 動能池（async_run_screener）
    today_str = date.today().strftime("%Y-%m-%d")
    top_db = await get_top_scores(limit=20, score_date=today_str)
    data_is_live = False
    if top_db:
        buy_candidates = top_db[:3]
        avoid_candidates_pool = [r for r in top_db if r.get("total_score", 50) < 30][:3]
    else:
        # 今日無 DB 資料，改用即時市場資料
        data_is_live = True
        from .report_screener import async_run_screener
        live_rows = await async_run_screener("momentum", limit=20)

        def _live_to_dict(r) -> dict:
            return {
                "stock_code":         r.stock_id,
                "stock_name":         r.name,
                "total_score":        r.model_score,
                "foreign_consec_buy": r.foreign_buy_days,
                "three_margins_up":   False,
                "ma_aligned":         r.ma20_slope > 0,
                "kd_golden_cross":    False,
            }

        buy_candidates = [_live_to_dict(r) for r in live_rows[:3]]
        # Ranks 4-6 → observe list
        top_db = [_live_to_dict(r) for r in live_rows[3:6]]
        avoid_candidates_pool = []

    avoid_candidates = avoid_candidates_pool if avoid_candidates_pool else []

    # 判斷資料實際日期，若非今日則顯示警告
    data_date = top_db[0].get("score_date", today_str) if top_db else today_str
    is_stale = data_date != today_str and not data_is_live
    date_label = date.fromisoformat(str(data_date)).strftime("%m/%d") if not data_is_live else date.today().strftime("%m/%d")

    title_suffix = f"⚠️ 資料日期 {date_label}（pipeline 待更新）" if is_stale else date.today().strftime("%m/%d")
    lines = [
        f"📊 今日操作建議 {title_suffix}",
        "─" * 24,
        f"市場狀態：{regime_label}",
        "",
    ]

    # 買進建議
    if buy_candidates:
        lines.append("🟢 買進候選：")
        for s in buy_candidates:
            reasons = []
            if s.get("foreign_consec_buy", 0) >= 3:
                reasons.append(f"外資連買{s['foreign_consec_buy']}日")
            if s.get("three_margins_up"):
                reasons.append("三率齊升")
            if s.get("ma_aligned"):
                reasons.append("均線多頭")
            if s.get("kd_golden_cross"):
                reasons.append("KD交叉")
            reason_str = "、".join(reasons) if reasons else "當日漲幅居前，沒有其他資料佐證"
            lines.append(f"  {s['stock_code']} {s.get('stock_name','')}（{reason_str}）")
    else:
        lines.append("🟢 買進候選：暫無明確訊號，建議觀望")

    lines.append("")

    # 觀察清單（中等評分；live fallback 直接取 ranks 4-6）
    buy_codes = {s["stock_code"] for s in buy_candidates}
    if data_is_live:
        observe = top_db[:3]  # top_db is live_rows[3:6] in live path
    else:
        observe = [s for s in top_db
                   if 50 <= s.get("total_score", 0) < 70
                   and s["stock_code"] not in buy_codes][:3] if top_db else []
    if observe:
        lines.append("🟡 觀察清單：")
        for s in observe:
            score_label = f"評分{s.get('total_score', 0):.0f}" if s.get('total_score') else "即時動能"
            lines.append(f"  {s['stock_code']} {s.get('stock_name','')}（{score_label}，持續觀察）")
    else:
        lines.append("🟡 觀察清單：評分中等個股尚無明確催化劑")

    lines.append("")

    # 避免清單
    if avoid_candidates:
        lines.append("🔴 暫時避免：")
        for s in avoid_candidates[:3]:
            lines.append(f"  {s['stock_code']} {s.get('stock_name','')}（評分偏低{s['total_score']}）")
    elif regime == "bear":
        lines.append("🔴 暫時避免：市場空頭，建議降低持倉比重")
    else:
        lines.append("🔴 暫時避免：無特別警示標的")

    # AI 總結
    body = "\n".join(lines)
    ai_comment = await _ai_daily_comment(body, regime, buy_candidates)
    if ai_comment:
        lines.append(f"\n🤖 AI 總結\n{ai_comment}")

    return "\n".join(lines)


# ── 個股深度分析 ──────────────────────────────────────────────────────────────

async def analyze_stock_for_line(stock_code: str) -> str:
    """
    /ai {code} 的回覆格式：
    [代碼 名稱]
    趨勢：...
    籌碼：...
    技術：...
    建議：...
    """
    from .twse_service import fetch_realtime_quote, fetch_kline
    from .chip_service import fetch_chip_history
    from .screener_engine import get_stock_score
    from .indicator_engine import calc_mas, calc_kd, detect_kd_cross

    # 報價
    try:
        q = await fetch_realtime_quote(stock_code)
    except Exception as e:
        q = {}

    name  = q.get("name", stock_code)
    price = q.get("price", 0)
    chg   = q.get("change_pct")

    # 技術指標
    trend_desc = "未知"
    tech_desc  = ""
    try:
        kline  = await fetch_kline(stock_code)
        closes = [float(k["close"]) for k in kline if k.get("close")]
        highs  = [float(k["high"])  for k in kline if k.get("high")]
        lows   = [float(k["low"])   for k in kline if k.get("low")]
        if len(closes) >= 20:
            mas = calc_mas(closes, [5, 20, 60])
            ma5, ma20, ma60 = mas.get(5), mas.get(20), mas.get(60)
            golden_cross, k, d = detect_kd_cross(highs, lows, closes)

            if ma5 and ma20 and ma60:
                if closes[-1] > ma5 > ma20 > ma60:
                    trend_desc = "多頭排列 📈 均線向上"
                elif closes[-1] < ma5 < ma20:
                    trend_desc = "空頭排列 📉 均線向下"
                else:
                    trend_desc = "盤整震盪 ↔️ 均線糾結"

            tech_parts = []
            if golden_cross:  tech_parts.append("KD黃金交叉")
            elif k < 20:      tech_parts.append(f"KD超賣({k:.0f})")
            elif k > 80:      tech_parts.append(f"KD超買({k:.0f})")
            if ma5:           tech_parts.append(f"MA5={ma5:.1f}")
            if ma20:          tech_parts.append(f"MA20={ma20:.1f}")
            tech_desc = "、".join(tech_parts) if tech_parts else "技術中性"
    except Exception as e:
        logger.error(f"[Advisor] tech error {stock_code}: {e}")

    # 籌碼
    chip_desc = "籌碼資料不足"
    try:
        chips = await fetch_chip_history(stock_code, 10)
        if chips:
            foreign_net_5 = sum(c.get("foreign_net", 0) for c in chips[-5:])
            trust_net_5   = sum(c.get("trust_net", 0)   for c in chips[-5:])
            consec = 0
            for c in reversed(chips):
                if c.get("foreign_net", 0) > 0:
                    consec += 1
                else:
                    break
            parts = []
            if consec >= 3:    parts.append(f"外資連買{consec}日")
            elif foreign_net_5 > 0: parts.append(f"外資近5日+{foreign_net_5:,}張")
            elif foreign_net_5 < 0: parts.append(f"外資近5日{foreign_net_5:,}張 ⚠️")
            if trust_net_5 > 0: parts.append(f"投信淨買+{trust_net_5:,}張")
            chip_desc = "、".join(parts) if parts else "法人無明顯動向"
    except Exception as e:
        logger.error(f"[Advisor] chip error {stock_code}: {e}")

    # 評分
    score_desc = ""
    try:
        score = await get_stock_score(stock_code)
        if score:
            score_desc = (
                f"總分{score['total_score']:.0f} "
                f"(基:{score['fundamental_score']:.0f} "
                f"籌:{score['chip_score']:.0f} "
                f"技:{score['technical_score']:.0f})"
            )
    except Exception as e:
        pass

    # 操作建議（AI 生成）
    suggestion = await _ai_stock_advice(
        stock_code, name, price, chg, trend_desc, chip_desc, tech_desc, score_desc
    )

    from .twse_service import pct_text
    return (
        f"[{stock_code} {name}]\n"
        f"現價：{price}  {pct_text(chg, 2)}\n"
        f"\n📈 趨勢\n{trend_desc}\n"
        f"\n🏛 籌碼\n{chip_desc}\n"
        f"\n📐 技術\n{tech_desc}\n"
        + (f"\n📊 AI評分\n{score_desc}\n" if score_desc else "")
        + f"\n💡 建議\n{suggestion}"
    )


# ── 即時警報偵測 ──────────────────────────────────────────────────────────────

async def check_realtime_alerts(stock_code: str) -> list[str]:
    """
    偵測爆量、外資連買、突破新高訊號
    供每 5 分鐘排程或用戶查詢使用
    """
    alerts = []
    try:
        from .twse_service import fetch_trigger_quote, fetch_kline
        from .chip_service import fetch_chip_history

        q = await fetch_trigger_quote(stock_code)      # 只認今天的成交；沒有就不判斷量價
        price, volume = q.get("price") or 0, (q.get("volume") or 0) * 1000      # K 線的量是股數

        today = str(q.get("as_of") or "")[:10]
        kline = [k for k in await fetch_kline(stock_code) if str(k.get("date"))[:10] < today] if q else []
        if len(kline) >= 20:
            avg_vol = sum(int(k["volume"]) for k in kline[-20:]) / 20
            if avg_vol > 0 and volume >= avg_vol * 2.5:
                alerts.append(f"⚡ {stock_code} 爆量！今天成交量已是 20 日均量的 {volume/avg_vol:.1f} 倍")
            high = max(float(k["close"]) for k in kline)
            if price > high:
                alerts.append(f"🏆 {stock_code} 超過近 {len(kline)} 個交易日的最高收盤 {high:.1f}")

        chips = (await fetch_chip_history(stock_code, 5)) or []
        consec = 0
        for c in reversed(chips):
            if c.get("foreign_net", 0) > 0:
                consec += 1
            else:
                break
        if consec >= 3:
            alerts.append(f"🏛 {stock_code} 外資連買 {consec} 日（資料到 {chips[-1].get('date') or '日期不明'}）")

    except Exception as e:
        logger.error(f"[Advisor] realtime alert error {stock_code}: {e}")

    return alerts


# ── 私有輔助函式 ──────────────────────────────────────────────────────────────

async def _get_regime() -> dict:
    try:
        from backtest.market_regime import get_market_regime
        return await get_market_regime()
    except Exception as e:
        return {"current": "unknown"}


def _rule_daily_comment(regime: str, candidates: list) -> str:
    """AI 不可用時的規則式操作心法"""
    regime_tips = {
        "bull":     ("多頭格局確立，動能強勁，可積極布局領漲個股。", "操作以順勢追強為主，嚴守停損紀律。"),
        "bear":     ("市場偏空，賣壓沉重，建議輕倉或空手應對。", "優先保本，切勿逆勢抄底，等待趨勢翻轉訊號。"),
        "sideways": ("盤整震盪格局，方向不明，操作宜輕倉觀望。", "等待關鍵支撐或壓力區突破再行動，耐心是關鍵。"),
    }
    lines = regime_tips.get(regime, ("市場訊號中性，建議謹慎評估後再操作。", "設好停損，控制部位大小，分批進出。"))
    n = len(candidates)
    if n >= 3:
        candidate_tip = f"今日共篩出 {n} 檔候選，優先關注高分且有法人支撐的個股。"
    elif n > 0:
        candidate_tip = f"候選標的較少（{n} 檔），宜謹慎篩選，確認多項訊號吻合再進場。"
    else:
        candidate_tip = "今日無明確候選，建議觀望等待市場出現清晰訊號。"
    return "\n".join([lines[0], lines[1], candidate_tip])


async def _ai_daily_comment(body: str, regime: str, candidates: list) -> str:
    if not settings.anthropic_api_key or _credit_exhausted():
        return _rule_daily_comment(regime, candidates)
    try:
        import anthropic
        regime_tips = {
            "bull":     "適合追漲動能，可放大持倉",
            "bear":     "以防禦為主，控制持倉比重",
            "sideways": "適合波段操作，設好停損",
        }
        tip = regime_tips.get(regime, "")
        client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        msg = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=150,
            messages=[{
                "role": "user",
                "content": (
                    f"今日市場盤態：{regime}（{tip}）\n"
                    f"選股摘要：{body[:400]}\n\n"
                    "請用繁體中文寫2句今日操作心法，語氣簡潔有力。"
                ),
            }],
        )
        return msg.content[0].text.strip()
    except Exception as e:
        if "credit balance is too low" in str(e):
            _mark_credit_exhausted()
            logger.warning("[Advisor] Anthropic credit 耗盡，停止 AI 日報")
        else:
            logger.error(f"[Advisor] AI daily comment error: {e}")
        return _rule_daily_comment(regime, candidates)


async def _ai_stock_advice(code, name, price, chg, trend, chip, tech, score) -> str:
    if not settings.anthropic_api_key or _credit_exhausted():
        # 無 API 時的規則建議
        if "多頭" in trend and "連買" in chip:
            return "多頭籌碼雙強，可考慮逢低布局，注意設好停損。"
        elif "空頭" in trend:
            return "目前偏空，建議觀望或減碼，等待趨勢轉折訊號。"
        return "技術中性，建議等待更明確突破訊號再操作。"
    try:
        import anthropic
        client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        msg = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=100,
            messages=[{
                "role": "user",
                "content": (
                    f"{code} {name} 現價{price} 漲跌{'不明' if chg is None else format(chg, '+.1f') + '%'}\n"
                    f"趨勢：{trend}\n籌碼：{chip}\n技術：{tech}\n{score}\n\n"
                    "請用30字內繁體中文給出具體操作建議（含進場條件或停損參考）。"
                ),
            }],
        )
        return msg.content[0].text.strip()
    except Exception as e:
        if "credit balance is too low" in str(e):
            _mark_credit_exhausted()
            logger.warning("[Advisor] Anthropic credit 耗盡，停止 AI 個股建議")
        else:
            logger.error(f"[Advisor] AI stock advice error: {e}")
        return "建議結合個人風險承受度操作。"

"""Analyst Consensus Engine — 計算多分析師共識強度並整合進 Alpha 系統"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from loguru import logger
from sqlalchemy import select, and_, func

SENTIMENT_SCORE = {
    "strong_bullish": +2.0,
    "bullish":        +1.0,
    "neutral":         0.0,
    "bearish":        -1.0,
    "strong_bearish": -2.0,
}


@dataclass
class ConsensusResult:
    stock_id:        str
    stock_name:      str
    consensus_score: float      # 0-100
    bullish_count:   int
    bearish_count:   int
    total_analysts:  int
    high_cred_count: int
    key_thesis:      list[str]
    analyst_names:   list[str] = field(default_factory=list)  # 提及此股的分析師名字
    is_divergent:    bool = False

    @property
    def strength_icons(self) -> str:
        if self.consensus_score >= 80:
            return "🔥🔥🔥"
        elif self.consensus_score >= 55:
            return "🔥🔥"
        elif self.consensus_score >= 30:
            return "🔥"
        return "─"

    def to_line_text(self) -> str:
        lines = [
            f"{self.strength_icons} {self.stock_id} {self.stock_name}",
            f"共識強度：{self.consensus_score:.0f}/100",
        ]
        if self.analyst_names:
            names_str = "、".join(self.analyst_names[:4])
            suffix = f" 等{len(self.analyst_names)}位" if len(self.analyst_names) > 4 else ""
            lines.append(f"分析師：{names_str}{suffix}")
        else:
            lines.append(f"提及：{self.total_analysts}位分析師（{self.high_cred_count}位高可信）")
        if self.key_thesis:
            lines.append(f"論點：{'、'.join(self.key_thesis[:2])}")
        if self.is_divergent:
            lines.append(f"⚠️ 高分歧：看多{self.bullish_count}位 vs 看空{self.bearish_count}位")
        return "\n".join(lines)


async def calculate_daily_consensus(days: int = 7) -> list[ConsensusResult]:
    """計算過去 N 日的分析師共識（升級版：Tier 加權 + 專長加成）"""
    from ..models.database import AsyncSessionLocal
    from ..models.models import AnalystCall, Analyst

    from .youtube_alpha_engine import clean_codes

    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    results: list[ConsensusResult] = []

    # Tier 加權表
    TIER_W = {"S": 1.5, "A": 1.0, "B": 0.5, "C": -0.3}

    async with AsyncSessionLocal() as db:
        r = await db.execute(select(Analyst).where(Analyst.is_active == True))
        analysts   = r.scalars().all()
        cred_map   = {a.analyst_id: a.reliability_score for a in analysts}
        win_map    = {a.analyst_id: a.win_rate for a in analysts}
        tier_map   = {a.analyst_id: getattr(a, "tier", "A") for a in analysts}
        spec_map   = {a.analyst_id: getattr(a, "specialty", "") for a in analysts}
        name_map   = {a.analyst_id: a.name for a in analysts}

        r2 = await db.execute(
            select(AnalystCall)
            .where(AnalystCall.date >= cutoff)
            .where(AnalystCall.analyst_id.in_(list(cred_map.keys())))
        )
        # 舊紀錄裡有把年份 2026 當成股票代號的，讀取時略過（資料保留不刪）
        calls = [c for c in r2.scalars().all() if clean_codes([c.stock_id], c.source_title or "")]

    # 取得股票族群資訊（for specialty bonus）
    stock_sector_map: dict[str, str] = {}
    try:
        from .report_screener import all_screener
        rows = all_screener(200)
        stock_sector_map = {r.stock_id: r.sector for r in rows}
    except Exception as e:
        pass

    # 按股票聚合
    stock_map: dict[str, list] = {}
    for c in calls:
        if c.stock_id not in stock_map:
            stock_map[c.stock_id] = []
        stock_map[c.stock_id].append(c)

    for stock_id, stock_calls in stock_map.items():
        total        = len(stock_calls)
        sector       = stock_sector_map.get(stock_id, "")
        bullish      = sum(1 for c in stock_calls if c.sentiment in ("bullish", "strong_bullish"))
        bearish      = sum(1 for c in stock_calls if c.sentiment in ("bearish", "strong_bearish"))
        high_cred    = sum(1 for c in stock_calls
                          if tier_map.get(c.analyst_id, "B") in ("S", "A"))

        # 升級加權共識分數：Tier × 專長加成 × DNA市場加成 × 情緒
        weighted_sum = 0.0
        weight_total = 0.0

        # 預載 DNA 加權（非同步，快取化）
        dna_weights: dict[str, float] = {}
        try:
            from .analyst_dna_engine import get_weighted_analysts
            weighted_list = await get_weighted_analysts(
                current_market="bull",   # 可從 regime_engine 取得實際市場狀態
                current_sector=sector,
            )
            dna_weights = {aid: w for aid, w in weighted_list}
        except Exception as e:
            pass

        for c in stock_calls:
            tier     = tier_map.get(c.analyst_id, "A")
            tier_w   = TIER_W.get(tier, 1.0)
            spec     = spec_map.get(c.analyst_id, "")
            sent_val = SENTIMENT_SCORE.get(c.sentiment, 0)

            # C 級反向處理
            if tier == "C" and sent_val > 0:
                sent_val = -abs(sent_val) * 0.3
            elif win_map.get(c.analyst_id, 0.5) < 0.35:
                sent_val = -sent_val * 0.3

            # 專長加成（符合族群 +20%）
            try:
                from .analyst_topic_engine import get_specialty_bonus
                bonus = get_specialty_bonus(spec, sector) if sector else 1.0
            except Exception as e:
                bonus = 1.0

            # DNA 市場加成（在對應市場加權使用）
            dna_bonus = dna_weights.get(c.analyst_id, 1.0)

            weighted_sum += tier_w * sent_val * bonus * dna_bonus
            weight_total += abs(tier_w) * bonus * max(dna_bonus, 0.1)

        if weight_total == 0:
            continue

        # 高分歧偵測：只看 S/A 級之間的分歧才重要
        sa_bullish = sum(1 for c in stock_calls
                         if c.sentiment in ("bullish", "strong_bullish")
                         and tier_map.get(c.analyst_id, "B") in ("S", "A"))
        sa_bearish = sum(1 for c in stock_calls
                         if c.sentiment in ("bearish", "strong_bearish")
                         and tier_map.get(c.analyst_id, "B") in ("S", "A"))

        raw_score = weighted_sum / weight_total   # -2 to +2
        consensus = (raw_score + 2) / 4 * 100   # 正規化到 0-100

        # 升級高分歧偵測：S/A 級之間的分歧才是真正值得注意的
        is_divergent = (sa_bullish > 0 and sa_bearish > 0 and abs(sa_bullish - sa_bearish) <= 1)

        # 整合論點
        all_points: list[str] = []
        for c in stock_calls:
            try:
                pts = json.loads(c.key_points or "[]")
                all_points.extend(pts)
            except Exception as e:
                pass
        unique_thesis = list(dict.fromkeys(all_points))[:3]

        # 收集分析師名字（去重，S/A 優先排序）
        seen_ids: set[str] = set()
        sorted_calls = sorted(
            stock_calls,
            key=lambda c: {"S": 0, "A": 1, "B": 2, "C": 3}.get(tier_map.get(c.analyst_id, "B"), 2)
        )
        analyst_names: list[str] = []
        for c in sorted_calls:
            if c.analyst_id not in seen_ids:
                seen_ids.add(c.analyst_id)
                display = name_map.get(c.analyst_id) or c.analyst_id
                analyst_names.append(display)

        # 取股票名稱：優先 DB 記錄，若空或等於 stock_id 則從 rt_cache 查詢中文名
        _raw_name = stock_calls[0].stock_name if stock_calls[0].stock_name else ""
        if not _raw_name or _raw_name == stock_id:
            try:
                from backend.services.report_screener import _rt_cache
                _raw_name = _rt_cache.get("prices", {}).get(stock_id, {}).get("name", "") or stock_id
            except Exception as e:
                _raw_name = stock_id
        stock_name = _raw_name

        results.append(ConsensusResult(
            stock_id        = stock_id,
            stock_name      = stock_name,
            consensus_score = round(consensus, 1),
            bullish_count   = bullish,
            bearish_count   = bearish,
            total_analysts  = total,
            high_cred_count = high_cred,
            key_thesis      = unique_thesis,
            analyst_names   = analyst_names,
            is_divergent    = is_divergent,
        ))

    results.sort(key=lambda r: -r.consensus_score)
    return results


async def save_consensus_to_db(results: list[ConsensusResult]):
    """儲存每日共識分數到資料庫"""
    from ..models.database import AsyncSessionLocal
    from ..models.models import AnalystConsensusDaily

    today = datetime.now().strftime("%Y-%m-%d")
    async with AsyncSessionLocal() as db:
        for res in results:
            r = await db.execute(
                select(AnalystConsensusDaily)
                .where(and_(
                    AnalystConsensusDaily.date == today,
                    AnalystConsensusDaily.stock_id == res.stock_id,
                ))
            )
            rec = r.scalar_one_or_none()
            if rec is None:
                rec = AnalystConsensusDaily(date=today, stock_id=res.stock_id)
                db.add(rec)
            rec.stock_name      = res.stock_name
            rec.consensus_score = res.consensus_score
            rec.bullish_count   = res.bullish_count
            rec.bearish_count   = res.bearish_count
            rec.total_analysts  = res.total_analysts
            rec.high_cred_count = res.high_cred_count
            rec.key_thesis      = "、".join(res.key_thesis)
            rec.is_divergent    = res.is_divergent
        await db.commit()
    logger.info(f"[consensus] saved {len(results)} consensus records")


async def get_stock_consensus(stock_id: str) -> ConsensusResult | None:
    """查詢特定股票的最新共識"""
    from ..models.database import AsyncSessionLocal
    from ..models.models import AnalystConsensusDaily
    from sqlalchemy import desc

    async with AsyncSessionLocal() as db:
        r = await db.execute(
            select(AnalystConsensusDaily)
            .where(AnalystConsensusDaily.stock_id == stock_id)
            .order_by(desc(AnalystConsensusDaily.date))
            .limit(1)
        )
        rec = r.scalar_one_or_none()

    if not rec:
        return None
    return ConsensusResult(
        stock_id        = rec.stock_id,
        stock_name      = rec.stock_name,
        consensus_score = rec.consensus_score,
        bullish_count   = rec.bullish_count,
        bearish_count   = rec.bearish_count,
        total_analysts  = rec.total_analysts,
        high_cred_count = rec.high_cred_count,
        key_thesis      = rec.key_thesis.split("、") if rec.key_thesis else [],
        is_divergent    = rec.is_divergent,
    )


async def get_stock_analyst_detail(stock_id: str, days: int = 14) -> dict | None:
    """
    查詢特定股票的多空觀點明細，供 /analyst {code} 指令使用。
    回傳 dict：bull_points, bear_points, bull_names, bear_names, conclusion, stock_name。
    """
    from ..models.database import AsyncSessionLocal
    from ..models.models import AnalystCall, Analyst

    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    async with AsyncSessionLocal() as db:
        r = await db.execute(
            select(AnalystCall)
            .where(AnalystCall.stock_id == stock_id)
            .where(AnalystCall.date >= cutoff)
            .order_by(AnalystCall.date.desc())
        )
        from .youtube_alpha_engine import clean_codes
        calls = [c for c in r.scalars().all() if clean_codes([c.stock_id], c.source_title or "")]
        if not calls:
            return None

        analyst_ids = list({c.analyst_id for c in calls})
        r2 = await db.execute(select(Analyst).where(Analyst.analyst_id.in_(analyst_ids)))
        analysts = r2.scalars().all()
        name_map = {a.analyst_id: a.name for a in analysts}

    # 取股票名稱
    stock_name = calls[0].stock_name or stock_id
    if not stock_name or stock_name == stock_id:
        try:
            from .report_screener import _rt_cache
            stock_name = _rt_cache.get("prices", {}).get(stock_id, {}).get("name", "") or stock_id
        except Exception as e:
            pass

    bull_calls = [c for c in calls if c.sentiment in ("bullish", "strong_bullish")]
    bear_calls = [c for c in calls if c.sentiment in ("bearish", "strong_bearish")]

    def _extract_points(call_list: list) -> list[str]:
        pts: list[str] = []
        for c in call_list:
            try:
                pts.extend(json.loads(c.key_points or "[]"))
            except Exception as e:
                pass
        return list(dict.fromkeys(pts))[:3]

    bull_points = _extract_points(bull_calls)
    bear_points = _extract_points(bear_calls)

    bull_names = list(dict.fromkeys(
        name_map.get(c.analyst_id, c.analyst_id) for c in bull_calls
    ))[:3]
    bear_names = list(dict.fromkeys(
        name_map.get(c.analyst_id, c.analyst_id) for c in bear_calls
    ))[:3]

    b, s, t = len(bull_calls), len(bear_calls), len(calls)
    if b > s * 2:
        conclusion = f"多方明顯佔優，{b}/{t} 位分析師看多"
    elif s > b * 2:
        conclusion = f"空方明顯佔優，{s}/{t} 位分析師看空"
    elif b > s:
        conclusion = f"多空分歧，多方略佔優（看多 {b} vs 看空 {s}）"
    elif s > b:
        conclusion = f"多空分歧，空方略佔優（看空 {s} vs 看多 {b}）"
    else:
        conclusion = f"多空均衡，分析師觀點中性（各 {b} 位）"

    return {
        "stock_id":   stock_id,
        "stock_name": stock_name,
        "bull_points": bull_points,
        "bear_points": bear_points,
        "bull_names":  bull_names,
        "bear_names":  bear_names,
        "bull_count":  b,
        "bear_count":  s,
        "total":       t,
        "conclusion":  conclusion,
    }


def get_consensus_boost(consensus: ConsensusResult | None) -> float:
    """計算信心指數調整值（供 decision_engine Step 11 使用）"""
    if consensus is None:
        return 0.0
    if consensus.is_divergent:
        return -5.0
    if consensus.consensus_score >= 75 and consensus.high_cred_count >= 3:
        return +5.0
    elif consensus.consensus_score >= 60 and consensus.high_cred_count >= 2:
        return +3.0
    elif consensus.consensus_score >= 80:
        return +2.0
    return 0.0


async def run_daily_consensus():
    """每日 17:00 計算並儲存共識"""
    try:
        results = await calculate_daily_consensus(days=7)
        await save_consensus_to_db(results)
        logger.info(f"[consensus] daily run complete: {len(results)} stocks")
    except Exception as e:
        logger.error(f"[consensus] daily run failed: {e}")

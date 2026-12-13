"""APScheduler — 排程任務"""
import asyncio
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger
import re
from ..models.database import AsyncSessionLocal
from ..services.line_push import push_line_messages

_morning_lock   = asyncio.Lock()
_weekly_lock    = asyncio.Lock()
_decision_lock  = asyncio.Lock()
_analyst_lock   = asyncio.Lock()


async def _push_failure_alert(task_name: str, error: str) -> None:
    """關鍵任務失敗時推播 LINE 警告給管理員（ADMIN_LINE_UID）"""
    try:
        import httpx
        from ..models.database import settings

        if not settings.line_channel_access_token:
            logger.warning("[Scheduler] LINE token 未設定，無法推送失敗通知")
            return

        admin_uid = os.getenv("ADMIN_LINE_UID", "")
        if not admin_uid:
            logger.warning("[Scheduler] ADMIN_LINE_UID 未設定，無法推送失敗通知")
            return

        text = (
            f"⚠️ 系統警告：{task_name} 失敗\n\n"
            f"錯誤：{str(error)[:200]}\n\n"
            f"請檢查伺服器日誌"
        )

        async with httpx.AsyncClient(timeout=15) as c:
            await push_line_messages(
                admin_uid,
                [{"type": "text", "text": text}],
                client=c,
                context="scheduler.failure_alert",
            )
        logger.info("[Scheduler] 失敗通知已推送：{}", task_name)
    except Exception as e:
        logger.error("[Scheduler] 推送失敗通知時出錯：{}", e)


def start_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="Asia/Taipei")

    # 每日早報 — 週一到週五 08:30
    scheduler.add_job(
        _run_morning_report,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=30, timezone="Asia/Taipei"),
        id="morning_report", replace_existing=True,
    )

    # 週報 — 週五 14:30（收盤後）
    scheduler.add_job(
        _run_weekly_report,
        CronTrigger(day_of_week="fri", hour=14, minute=30, timezone="Asia/Taipei"),
        id="weekly_report", replace_existing=True,
    )

    # 新聞爬蟲 — 週一到週五 08:00~18:00，每 30 分鐘
    scheduler.add_job(
        _run_scraper,
        CronTrigger(day_of_week="mon-fri", hour="8-18", minute="*/30", timezone="Asia/Taipei"),
        id="news_scraper", replace_existing=True,
    )

    # 警報檢查 — 交易時段每 3 分鐘
    scheduler.add_job(
        _check_alerts,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/3", timezone="Asia/Taipei"),
        id="alert_checker", replace_existing=True,
    )

    # 除權息資料更新 — 每日 07:00
    scheduler.add_job(
        _refresh_dividends,
        CronTrigger(day_of_week="mon-fri", hour=7, minute=0, timezone="Asia/Taipei"),
        id="dividend_refresh", replace_existing=True,
    )

    # 每月績效報告 — 每月1日 08:00
    scheduler.add_job(
        _run_monthly_report,
        CronTrigger(day=1, hour=8, minute=0, timezone="Asia/Taipei"),
        id="monthly_report", replace_existing=True,
    )

    # 大盤異常偵測 — 交易時段每 5 分鐘
    scheduler.add_job(
        _check_market_anomaly,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/5", timezone="Asia/Taipei"),
        id="market_anomaly", replace_existing=True,
    )

    # 績效快照 — 週一到週五 14:00
    scheduler.add_job(
        _snapshot_performance,
        CronTrigger(day_of_week="mon-fri", hour=14, minute=0, timezone="Asia/Taipei"),
        id="perf_snapshot", replace_existing=True,
    )

    # 每週選股推播 — 週五 15:00
    scheduler.add_job(
        _push_weekly_picks,
        CronTrigger(day_of_week="fri", hour=15, minute=0, timezone="Asia/Taipei"),
        id="weekly_picks", replace_existing=True,
    )

    # 財報提醒檢查 — 每日 08:15
    scheduler.add_job(
        _check_earnings_reminders,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=15, timezone="Asia/Taipei"),
        id="earnings_reminder", replace_existing=True,
    )

    # 自選股停損停利檢查 — 交易時段每 5 分鐘
    scheduler.add_job(
        _check_watchlist_triggers,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/5", timezone="Asia/Taipei"),
        id="watchlist_trigger", replace_existing=True,
    )

    # 市場掃描器 — 盤中 10:00、12:00、14:00 各推播一次
    scheduler.add_job(
        _run_market_scan,
        CronTrigger(day_of_week="mon-fri", hour="10,12,14", minute=0, timezone="Asia/Taipei"),
        id="market_scan", replace_existing=True,
    )

    # 股價預警區間掃描 — 盤中每 30 分鐘
    scheduler.add_job(
        _run_price_zone_alert,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/30", timezone="Asia/Taipei"),
        id="price_zone_alert", replace_existing=True,
    )

    # 法說會提醒推播 — 每日 08:00
    scheduler.add_job(
        _run_conference_reminder,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=5, timezone="Asia/Taipei"),
        id="conference_reminder", replace_existing=True,
    )

    # YouTube 分析師早報 — 每日 08:00（7大頻道新影片檢查+字幕分析+推播）
    scheduler.add_job(
        _run_youtube_morning_check,
        CronTrigger(hour=8, minute=0, timezone="Asia/Taipei"),
        id="youtube_morning_check", replace_existing=True,
    )

    # 自選股週度評級更新 — 每週一 07:30
    scheduler.add_job(
        _run_weekly_rating_update,
        CronTrigger(day_of_week="mon", hour=7, minute=30, timezone="Asia/Taipei"),
        id="weekly_rating", replace_existing=True,
    )

    # 黑天鵝預警掃描 — 每日 08:00 + 盤中 10:30、13:30
    scheduler.add_job(
        _run_black_swan_alert,
        CronTrigger(day_of_week="mon-fri", hour="8,10,13", minute=30, timezone="Asia/Taipei"),
        id="black_swan_alert", replace_existing=True,
    )

    # VIX 突破 30 警報 — 盤中每小時
    scheduler.add_job(
        _run_vix_alert,
        CronTrigger(day_of_week="mon-fri", hour="9-15", minute=0, timezone="Asia/Taipei"),
        id="vix_alert", replace_existing=True,
    )

    # 第四批排程 ─────────────────────────────────────────────────────────────
    # AI 選股競賽 — 週一 07:00 選股，週五 15:35 評分
    scheduler.add_job(
        _run_ai_contest_pick,
        CronTrigger(day_of_week="mon", hour=7, minute=0, timezone="Asia/Taipei"),
        id="ai_contest_pick", replace_existing=True,
    )
    scheduler.add_job(
        _run_ai_contest_score,
        CronTrigger(day_of_week="fri", hour=15, minute=35, timezone="Asia/Taipei"),
        id="ai_contest_score", replace_existing=True,
    )
    # 產業新聞早報 — 週一至五 08:20 推播
    scheduler.add_job(
        _run_industry_news_morning,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=20, timezone="Asia/Taipei"),
        id="industry_news_morning", replace_existing=True,
    )
    # 每月績效月報 — 每日 15:40 判斷是否為月底最後交易日
    scheduler.add_job(
        _run_monthly_report_check,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=40, timezone="Asia/Taipei"),
        id="monthly_report_check", replace_existing=True,
    )

    # 第五批排程 ─────────────────────────────────────────────────────────────
    # 開盤前增強簡報 — 週一至五 08:10（早於一般早報 08:30）
    scheduler.add_job(
        _run_premarket_brief,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=10, timezone="Asia/Taipei"),
        id="premarket_brief", replace_existing=True,
    )
    # 多空儀表板快照 — 盤中每 30 分鐘
    scheduler.add_job(
        _run_dashboard_snapshot,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/30", timezone="Asia/Taipei"),
        id="dashboard_snapshot", replace_existing=True,
    )
    # PCR 警報 — 盤中每小時（PCR > 1.5 推播）
    scheduler.add_job(
        _run_pcr_alert,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute=45, timezone="Asia/Taipei"),
        id="pcr_alert", replace_existing=True,
    )

    # 第六批排程 ─────────────────────────────────────────────────────────────
    # 盤後法人明細推播 — 每日 15:30
    scheduler.add_job(
        _run_inst_detail_push,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="inst_detail_push", replace_existing=True,
    )
    # 全市場融資概況 — 每日盤後 16:00
    scheduler.add_job(
        _run_margin_alert,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=0, timezone="Asia/Taipei"),
        id="margin_alert", replace_existing=True,
    )

    # 第八批排程 ─────────────────────────────────────────────────────────────
    # 週策略報告推播 — 每週日 20:00
    scheduler.add_job(
        _run_weekplan_push,
        CronTrigger(day_of_week="sun", hour=20, minute=0, timezone="Asia/Taipei"),
        id="weekplan_push", replace_existing=True,
    )

    # Alpha Pipeline — 18:00 Layer 1: 動能啟動掃描 + 資金流向
    scheduler.add_job(
        _run_pipeline_movers,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone="Asia/Taipei"),
        id="pipeline_movers", replace_existing=True,
    )

    # Alpha Pipeline — 18:15 Layer 2+3: 三層分類 + 六大過濾 + 族群輪動
    scheduler.add_job(
        _run_pipeline_scanner_filter,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=15, timezone="Asia/Taipei"),
        id="pipeline_scanner_filter", replace_existing=True,
    )

    # Alpha Pipeline — 18:30 Layer 4: Research + Alpha 衰退檢查
    scheduler.add_job(
        _run_pipeline_research,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=30, timezone="Asia/Taipei"),
        id="pipeline_research", replace_existing=True,
    )

    # Alpha Pipeline — 18:45 Layer 5: Portfolio Overlay + Conviction 計算
    scheduler.add_job(
        _run_pipeline_overlay_prep,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=45, timezone="Asia/Taipei"),
        id="pipeline_overlay_prep", replace_existing=True,
    )

    # Meta Alpha 週報 — 每週五 18:30
    scheduler.add_job(
        _run_meta_alpha_weekly,
        CronTrigger(day_of_week="fri", hour=18, minute=30, timezone="Asia/Taipei"),
        id="meta_alpha_weekly", replace_existing=True,
    )

    # Agent A — 數據員：每日 18:00 抓取並更新 FinMind 數據
    scheduler.add_job(
        _run_agent_a,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone="Asia/Taipei"),
        id="agent_a_pipeline", replace_existing=True,
    )

    # Agent B — 分析師：每日 18:30 計算三維度評分
    scheduler.add_job(
        _run_agent_b,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=30, timezone="Asia/Taipei"),
        id="agent_b_scoring", replace_existing=True,
    )

    # Agent C — 決策員：每日 19:00 產生 AI 推薦理由
    scheduler.add_job(
        _run_agent_c,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="agent_c_decision", replace_existing=True,
    )

    # 分點資料盤後更新 + 聰明錢警示 — 每日 19:00
    scheduler.add_job(
        _update_broker_data,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="broker_data_update", replace_existing=True,
    )

    # 持倉健康報告 — 每日 19:00 推播（portfolio_overlay）
    scheduler.add_job(
        _push_portfolio_overlay,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="portfolio_overlay", replace_existing=True,
    )

    # 產業情緒分析 — 每日 20:00（新聞累積後分析）
    scheduler.add_job(
        _run_industry_sentiment,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=0, timezone="Asia/Taipei"),
        id="industry_sentiment", replace_existing=True,
    )

    # AI 日報操作建議 — 每日 19:30 推播
    scheduler.add_job(
        _push_daily_advice,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=30, timezone="Asia/Taipei"),
        id="daily_advice", replace_existing=True,
    )

    # 每日決策報告 — 19:30 推播（decision_engine）
    scheduler.add_job(
        _push_daily_decision,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=30, timezone="Asia/Taipei"),
        id="daily_decision", replace_existing=True,
    )

    # Feedback 自動調整 feature 權重 — 每週日 22:00
    scheduler.add_job(
        _auto_adjust_feature_weights,
        CronTrigger(day_of_week="sun", hour=22, minute=0, timezone="Asia/Taipei"),
        id="feature_weight_adjust", replace_existing=True,
    )

    # 推薦結果回填 — 每日 15:30 盤後回填 5d/10d 股價
    scheduler.add_job(
        _backfill_recommendation_prices,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="rec_backfill", replace_existing=True,
    )

    # 08:30 盤前選股表（動能 + 全維度）
    scheduler.add_job(
        _push_morning_picks,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=30, timezone="Asia/Taipei"),
        id="morning_picks", replace_existing=True,
    )

    # 19:30 收盤後選股表（今日收盤後三張圖）
    scheduler.add_job(
        _push_group_report,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=30, timezone="Asia/Taipei"),
        id="group_report", replace_existing=True,
    )

    # 週五 15:00 本週績效 + 下週潛力股
    scheduler.add_job(
        _push_friday_summary,
        CronTrigger(day_of_week="fri", hour=15, minute=0, timezone="Asia/Taipei"),
        id="friday_summary", replace_existing=True,
    )

    # 評分權重自動調整 — 每週一 08:00
    scheduler.add_job(
        _adjust_scoring_weights,
        CronTrigger(day_of_week="mon", hour=8, minute=0, timezone="Asia/Taipei"),
        id="weight_adjust", replace_existing=True,
    )

    # 聰明錢訊號推播 — 每日 18:30（盤後）
    scheduler.add_job(
        _push_smart_money,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=30, timezone="Asia/Taipei"),
        id="smart_money", replace_existing=True,
    )

    # ── 新功能排程（第一批）──────────────────────────────────────────────────

    scheduler.add_job(
        _push_ai_feed,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=31, timezone="Asia/Taipei"),
        id="ai_feed", replace_existing=True,
    )
    scheduler.add_job(
        _run_smart_alert,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/30", timezone="Asia/Taipei"),
        id="smart_alert_v2", replace_existing=True,
    )
    scheduler.add_job(
        _run_event_alert_scan,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/30", timezone="Asia/Taipei"),
        id="event_alert_scan", replace_existing=True,
    )
    scheduler.add_job(
        _push_watchlist_daily,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="watchlist_daily", replace_existing=True,
    )
    scheduler.add_job(
        _run_breadth_check,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/15", timezone="Asia/Taipei"),
        id="market_breadth", replace_existing=True,
    )

    # ── Analyst Intelligence System 排程 ─────────────────────────────────

    # 16:00 抓取 YouTube 新影片並分析
    scheduler.add_job(
        _run_youtube_fetch,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=0, timezone="Asia/Taipei"),
        id="youtube_fetch", replace_existing=True,
    )
    # 16:30 觀點轉變偵測（抓片完成後）
    scheduler.add_job(
        _run_analyst_alert_check,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=30, timezone="Asia/Taipei"),
        id="analyst_alert_check", replace_existing=True,
    )
    # 17:00 更新分析師績效 + 計算共識 + 話題統計
    scheduler.add_job(
        _run_analyst_performance,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone="Asia/Taipei"),
        id="analyst_performance", replace_existing=True,
    )
    # 每月1日 00:00 重新評定 Tier
    scheduler.add_job(
        _run_monthly_tier_update,
        CronTrigger(day=1, hour=0, minute=0, timezone="Asia/Taipei"),
        id="monthly_tier_update", replace_existing=True,
    )
    # 20:00 推送共識報告（每日）
    scheduler.add_job(
        _push_analyst_consensus,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=0, timezone="Asia/Taipei"),
        id="analyst_consensus_push", replace_existing=True,
    )

    # ── 警報批次推送（每日最多 2 次）─────────────────────────────────────────
    # 12:00 整合上午所有警報（09:00–12:00 觸發的）
    scheduler.add_job(
        _push_morning_alerts,
        CronTrigger(day_of_week="mon-fri", hour=12, minute=0, timezone="Asia/Taipei"),
        id="morning_alert_flush", replace_existing=True,
    )
    # 15:30 整合下午所有警報（12:00–15:30 觸發的）
    scheduler.add_job(
        _push_afternoon_alerts,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="afternoon_alert_flush", replace_existing=True,
    )

    # ── 新功能排程（第三批/最終批）──────────────────────────────────────────

    # 17:30 Autonomous Daily Research
    scheduler.add_job(
        _push_autonomous_research,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=30, timezone="Asia/Taipei"),
        id="autonomous_research", replace_existing=True,
    )
    # 18:00 完整 AI Hedge Fund Agent 流程
    scheduler.add_job(
        _run_hedge_fund_agent,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone="Asia/Taipei"),
        id="hedge_fund_agent_run", replace_existing=True,
    )
    # 19:00 Smart Money 推送
    scheduler.add_job(
        _push_smart_money_v2,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="smart_money_v2", replace_existing=True,
    )
    # 19:30 AI Agent 決策報告推送
    scheduler.add_job(
        _push_agent_report,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=30, timezone="Asia/Taipei"),
        id="agent_report", replace_existing=True,
    )
    # 週五 公開投組排行更新
    scheduler.add_job(
        _update_public_rankings,
        CronTrigger(day_of_week="fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="public_rankings", replace_existing=True,
    )

    # ── 新功能排程（第二批）──────────────────────────────────────────────────

    # 18:00 RS Ranking + Breadth 收盤計算
    scheduler.add_job(
        _run_post_market_breadth,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone="Asia/Taipei"),
        id="post_market_breadth", replace_existing=True,
    )
    # 18:30 Sector Heatmap 生成推送
    scheduler.add_job(
        _push_sector_heatmap,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=30, timezone="Asia/Taipei"),
        id="sector_heatmap", replace_existing=True,
    )
    # 19:30 AI Portfolio Manager 建議推送
    scheduler.add_job(
        _push_portfolio_manager,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=30, timezone="Asia/Taipei"),
        id="portfolio_manager_advice", replace_existing=True,
    )
    # 每週五 18:00 Mistake Detector 週報
    scheduler.add_job(
        _push_mistake_detector,
        CronTrigger(day_of_week="fri", hour=18, minute=0, timezone="Asia/Taipei"),
        id="mistake_detector_weekly", replace_existing=True,
    )

    # ── Production Grade Quant Infrastructure 排程 ──────────────────────────

    # 系統健康監控 — 每 30 分鐘（交易日）
    scheduler.add_job(
        _run_system_health_check,
        CronTrigger(day_of_week="mon-fri", hour="8-20", minute="*/30", timezone="Asia/Taipei"),
        id="system_health_check", replace_existing=True,
    )

    # ── 市場情報作戰中心排程 ──────────────────────────────────────────────────────

    # 每日 20:00 市場敘事地圖計算 + 推播
    scheduler.add_job(
        _push_narrative_map,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=0, timezone="Asia/Taipei"),
        id="narrative_map_push", replace_existing=True,
    )
    # 每日 20:30 委員會批次投票（重點個股）
    scheduler.add_job(
        _run_committee_batch,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=30, timezone="Asia/Taipei"),
        id="committee_batch", replace_existing=True,
    )
    # 每週五 21:30 因子自動調權
    scheduler.add_job(
        _run_self_learning_weights,
        CronTrigger(day_of_week="fri", hour=21, minute=30, timezone="Asia/Taipei"),
        id="self_learning_weights", replace_existing=True,
    )
    # 每週一 08:05 總經週報
    scheduler.add_job(
        _push_macro_weekly,
        CronTrigger(day_of_week="mon", hour=8, minute=5, timezone="Asia/Taipei"),
        id="macro_weekly", replace_existing=True,
    )

    # 每週一 08:10 法說會日曆提醒
    scheduler.add_job(
        _push_investor_meetings,
        CronTrigger(day_of_week="mon", hour=8, minute=10, timezone="Asia/Taipei"),
        id="investor_meetings_weekly", replace_existing=True,
    )

    # ── 分析師入職沙盒 + DNA 排程 ──────────────────────────────────────────────

    # 每日 17:30 沙盒評估（在 YouTube 抓片後）
    scheduler.add_job(
        _run_sandbox_daily_eval,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=30, timezone="Asia/Taipei"),
        id="sandbox_daily_eval", replace_existing=True,
    )
    # 每週五 21:00 DNA 重新計算
    scheduler.add_job(
        _run_dna_weekly_update,
        CronTrigger(day_of_week="fri", hour=21, minute=0, timezone="Asia/Taipei"),
        id="dna_weekly_update", replace_existing=True,
    )

    # ── 市場情報作戰系統排程 ─────────────────────────────────────────────────

    # 15:30 盤後：週期/領先/法人足跡掃描
    scheduler.add_job(
        _run_market_intel_scan,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="market_intel_scan", replace_existing=True,
    )
    # 16:30 分析師觀點飄移偵測（YouTube 抓完後）
    scheduler.add_job(
        _run_drift_detection_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=30, timezone="Asia/Taipei"),
        id="drift_detection", replace_existing=True,
    )
    # 17:00 過熱/壓力計算 + 推送
    scheduler.add_job(
        _push_euphoria_stress,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone="Asia/Taipei"),
        id="euphoria_stress_push", replace_existing=True,
    )
    # 20:30 AI 多空辯論（重點個股）
    scheduler.add_job(
        _push_ai_debate,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=30, timezone="Asia/Taipei"),
        id="ai_debate_push", replace_existing=True,
    )
    # 每週五 19:00 預測市場快照 + 上週結算
    scheduler.add_job(
        _run_prediction_market_weekly,
        CronTrigger(day_of_week="fri", hour=19, minute=0, timezone="Asia/Taipei"),
        id="prediction_market_weekly", replace_existing=True,
    )
    scheduler.add_job(
        _run_self_optimizer,
        CronTrigger(day_of_week="mon-fri", hour=20, minute=0, timezone="Asia/Taipei"),
        id="self_optimizer", replace_existing=True,
    )
    scheduler.add_job(
        _run_auto_improve,
        CronTrigger(day_of_week="mon-fri", hour=7, minute=0, timezone="Asia/Taipei"),
        id="auto_improve", replace_existing=True,
    )

    # 資料庫備份到 Google Drive — 每日 02:00
    scheduler.add_job(
        _run_db_backup,
        CronTrigger(hour=2, minute=0, timezone="Asia/Taipei"),
        id="db_backup", replace_existing=True,
    )

    # 停損停利掃描 — 週一到週五 09:00-13:30，每 30 分鐘
    scheduler.add_job(
        _scan_stop_loss,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*/30", timezone="Asia/Taipei"),
        id="stop_loss_scanner", replace_existing=True,
    )

    # 除權息提醒 — 週一到週五 08:15（早於早報，先提醒再出早報）
    scheduler.add_job(
        _scan_dividend_reminders,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=15, timezone="Asia/Taipei"),
        id="dividend_reminder", replace_existing=True,
    )

    # 自選股晨報推送 — 週一到週五 08:45（盤前）
    scheduler.add_job(
        _push_watchlist_morning,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone="Asia/Taipei"),
        id="watchlist_morning", replace_existing=True,
    )

    # 大盤情緒指數晨間推送 — 週一到週五 08:47（盤前，緊接自選股晨報）
    scheduler.add_job(
        _push_morning_sentiment,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=47, timezone="Asia/Taipei"),
        id="morning_sentiment", replace_existing=True,
    )

    # 產業強度推送 — 週一到週五 15:05（盤後）
    scheduler.add_job(
        _push_sector_strength,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=5, timezone="Asia/Taipei"),
        id="sector_strength_push", replace_existing=True,
    )

    # 操盤日記推播 — 週一到週五 21:00
    scheduler.add_job(
        _push_diary_report,
        CronTrigger(day_of_week="mon-fri", hour=21, minute=0, timezone="Asia/Taipei"),
        id="diary_report", replace_existing=True,
    )

    # ── 新功能排程（功能 3/4/6）──────────────────────────────────────────────

    # 選擇權結算日提醒 — 每日 08:32（盤前）
    scheduler.add_job(
        _push_opex_alert,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=32, timezone="Asia/Taipei"),
        id="opex_alert", replace_existing=True,
    )

    # 籌碼異動警報 — 每日 15:32（收盤後）
    scheduler.add_job(
        _push_chip_alerts,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=32, timezone="Asia/Taipei"),
        id="chip_alerts", replace_existing=True,
    )

    # 每日交易計畫（文字版含進場/停損/目標價）— 每日 08:35
    scheduler.add_job(
        _push_daily_trade_plan,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=35, timezone="Asia/Taipei"),
        id="daily_trade_plan", replace_existing=True,
    )

    # ── Batch 9 排程 ──────────────────────────────────────────────────────────
    # 盤中解說推播 — 10:30 + 13:00（週一至五）
    scheduler.add_job(
        _run_midday_push,
        CronTrigger(day_of_week="mon-fri", hour=10, minute=30, timezone="Asia/Taipei"),
        id="midday_push_1030", replace_existing=True,
    )
    scheduler.add_job(
        _run_midday_push,
        CronTrigger(day_of_week="mon-fri", hour=13, minute=0, timezone="Asia/Taipei"),
        id="midday_push_1300", replace_existing=True,
    )
    # 技術評級每日更新 + 推播 — 15:30 收盤後（週一至五）
    scheduler.add_job(
        _run_techrating_update,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="techrating_update", replace_existing=True,
    )

    # ── Batch 10 排程 ─────────────────────────────────────────────────────────
    # 即時新聞快訊 — 每 30 分鐘（09:00–21:00，含週末）
    scheduler.add_job(
        _run_breaking_news_push,
        CronTrigger(hour="9-21", minute="*/30", timezone="Asia/Taipei"),
        id="breaking_news_push", replace_existing=True,
    )
    # AI學習結果追蹤 — 每日 07:00（檢查到期預測）
    scheduler.add_job(
        _run_ailearn_check,
        CronTrigger(hour=7, minute=0, timezone="Asia/Taipei"),
        id="ailearn_check", replace_existing=True,
    )
    # ── Batch 11 排程 ──────────────────────────────────────────────────────
    # 每日問答推播 — 每日 08:00（晨間投資思考）
    scheduler.add_job(
        _run_daily_qa_push,
        CronTrigger(hour=8, minute=0, timezone="Asia/Taipei"),
        id="daily_qa_push", replace_existing=True,
    )
    # 每日投資智慧推播 — 每日 08:05（稍後於問答）
    scheduler.add_job(
        _run_wisdom_push,
        CronTrigger(hour=8, minute=5, timezone="Asia/Taipei"),
        id="wisdom_push", replace_existing=True,
    )
    # ── Batch 12 排程 ──────────────────────────────────────────────────────
    # 每週精選報告 — 每週五 15:30（收盤後推播）
    scheduler.add_job(
        _run_weekly_picks_push,
        CronTrigger(day_of_week="fri", hour=15, minute=30, timezone="Asia/Taipei"),
        id="weekly_picks_push", replace_existing=True,
    )
    # 配對監控警報 — 每日盤中（10:00/13:00 各一次）
    scheduler.add_job(
        _run_pair_monitor_alerts,
        CronTrigger(day_of_week="mon-fri", hour="10,13", minute=0, timezone="Asia/Taipei"),
        id="pair_monitor_alerts", replace_existing=True,
    )
    # 系統健康定時檢查 — 每日 06:00（部署前警告）
    scheduler.add_job(
        _run_system_health_check,
        CronTrigger(hour=6, minute=0, timezone="Asia/Taipei"),
        id="system_health_check", replace_existing=True,
    )
    # ── Batch 13 排程 ──────────────────────────────────────────────────────
    # 盤後深度覆盤 — 每日 16:30（收盤後 30 分鐘）
    scheduler.add_job(
        _run_deep_review_push,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=30, timezone="Asia/Taipei"),
        id="deep_review_push", replace_existing=True,
    )

    # 每日判斷的資料掃描 — 07:40（08:45 推播前完成，失敗會重試）
    scheduler.add_job(
        _run_judgement_scan,
        CronTrigger(day_of_week="mon-fri", hour=7, minute=40, timezone="Asia/Taipei"),
        id="judgement_scan", replace_existing=True, misfire_grace_time=1800,
    )
    # ── 精簡推播：08:45 精簡早報 ──────────────────────────────────────────────
    scheduler.add_job(
        _run_compact_morning,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone="Asia/Taipei"),
        id="compact_morning", replace_existing=True, misfire_grace_time=3600,
    )
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    # 重啟跨過 07:40 或 08:45 就補跑一次（已送過的不會重複）
    scheduler.add_job(
        _run_judgement_catch_up, "date", run_date=datetime.now(ZoneInfo("Asia/Taipei")) + timedelta(seconds=60),
        id="judgement_catch_up", replace_existing=True, misfire_grace_time=600,
    )
    # ── 精簡推播：15:00 收盤總結 ──────────────────────────────────────────────
    scheduler.add_job(
        _run_closing_summary,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=0, timezone="Asia/Taipei"),
        id="closing_summary", replace_existing=True,
    )

    _apply_line_quota_safe_mode(scheduler)
    scheduler.start()
    logger.info("[Scheduler] 啟動完成：精簡早報 08:45 / 收盤總結 15:00")

    global _scheduler_instance
    _scheduler_instance = scheduler
    return scheduler


# 全域 scheduler 參照（供 /notify 動態開關使用）
_scheduler_instance: "AsyncIOScheduler | None" = None


def get_scheduler() -> "AsyncIOScheduler | None":
    return _scheduler_instance


def _apply_line_quota_safe_mode(scheduler: AsyncIOScheduler) -> None:
    # 精簡模式：移除所有選配推播任務，只保留基礎設施與兩個整合推播
    # 個別任務可透過 LINE /notify on <job_id> 動態恢復

    # 永遠保留（基礎設施）：news_scraper, db_backup, system_health_check,
    #   ailearn_check, market_anomaly, dividend_refresh, stop_loss_scanner,
    #   alert_checker, watchlist_trigger, event_alert_scan, market_breadth,
    #   rec_backfill, perf_snapshot, feature_weight_adjust, weight_adjust,
    #   monthly_tier_update, self_learning_weights, dna_weekly_update,
    #   post_market_breadth, pipeline_*, agent_a_*, agent_b_*,
    #   youtube_fetch, analyst_performance, sandbox_daily_eval,
    #   market_intel_scan, drift_detection, self_optimizer, auto_improve,
    #   public_rankings, industry_sentiment, broker_data_update,
    #   compact_morning, closing_summary

    all_optional_push_jobs = {
        # 盤前推播群
        "morning_report", "industry_news_morning", "premarket_brief",
        "daily_trade_plan", "daily_qa_push", "wisdom_push",
        "conference_reminder", "opex_alert", "ai_feed",
        "youtube_morning_check", "earnings_reminder",
        "macro_weekly", "investor_meetings_weekly", "ai_contest_pick",
        "morning_picks", "watchlist_morning", "morning_sentiment",
        # 盤中推播群
        "market_scan", "dashboard_snapshot", "pcr_alert",
        "black_swan_alert", "vix_alert",
        "midday_push_1030", "midday_push_1300",
        "morning_alert_flush", "smart_alert_v2",
        "price_zone_alert", "pair_monitor_alerts", "breaking_news_push",
        # 收盤後推播群
        "chip_alerts", "afternoon_alert_flush", "techrating_update",
        "sector_strength_push", "inst_detail_push", "margin_alert",
        "deep_review_push", "analyst_alert_check", "euphoria_stress_push",
        "autonomous_research", "hedge_fund_agent_run",
        "sector_heatmap", "smart_money", "smart_money_v2",
        "watchlist_daily", "portfolio_overlay", "agent_c_decision",
        "daily_advice", "daily_decision", "group_report",
        "portfolio_manager_advice", "agent_report",
        "analyst_consensus_push", "narrative_map_push",
        "ai_debate_push", "committee_batch", "diary_report",
        # 週/月推播群
        "weekly_report", "weekly_picks", "weekly_picks_push",
        "friday_summary", "ai_contest_score", "meta_alpha_weekly",
        "mistake_detector_weekly", "prediction_market_weekly",
        "weekplan_push", "monthly_report_check", "monthly_report",
        "weekly_rating", "pipeline_movers",
    }

    removed = []
    for job_id in all_optional_push_jobs:
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
            removed.append(job_id)

    logger.info(
        f"[Scheduler] 精簡模式：已停用 {len(removed)} 個選配推播任務。"
        f"使用 /notify list 查看，/notify on <job> 恢復個別推播。"
    )


async def _run_judgement_catch_up():
    from ..services.daily_judgement import catch_up
    try:
        await catch_up()
    except Exception as e:
        logger.error(f"[Scheduler] judgement catch-up failed: {e}")
        await _push_failure_alert("今日判斷補送", e)


async def _run_judgement_scan():
    from ..services.ai_council import run_daily
    from ..services.daily_judgement import morning_scan_job
    await morning_scan_job()
    await run_daily()


async def _push_diary_report():
    """週一到週五 21:00 — 推播操盤日記給所有訂閱者"""
    try:
        from ..services.diary_service import generate_diary
        from ..models.models import Subscriber
        from sqlalchemy import select

        async with AsyncSessionLocal() as db:
            r = await db.execute(
                select(Subscriber).where(Subscriber.subscribed_morning == True)
            )
            subs = r.scalars().all()

        if not subs:
            logger.info("[Diary] 無訂閱者，跳過推播")
            return

        # Generate diary once (no uid = market-wide view)
        text = await generate_diary("")
        msg = [{"type": "text", "text": text[:4800]}]

        import httpx
        async with httpx.AsyncClient(timeout=20) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id, msg,
                        client=c, context="scheduler.diary_report",
                    )
                except Exception as e:
                    logger.warning(f"[Diary] push failed for {sub.line_user_id[:8]}: {e}")

        logger.info(f"[Diary] 操盤日記已推播給 {len(subs)} 位訂閱者")
    except Exception as e:
        logger.error(f"[Diary] job failed: {e}")


async def _run_db_backup():
    """每日 02:00 — PostgreSQL 備份到 Google Drive"""
    try:
        from ..services.backup_service import run_backup
        result = await run_backup()
        if result["ok"]:
            logger.info("[Backup] 成功：{} ({:.2f} MB)", result["filename"], result.get("size_mb", 0))
        else:
            logger.error("[Backup] 失敗：{}", result["error"])
    except Exception as e:
        logger.error("[Backup] job 異常：{}", e)


async def _scan_stop_loss():
    """盤中每 30 分鐘掃描停損停利，觸發時推播 LINE"""
    try:
        from ..services.stop_loss_service import scan_and_alert
        n = await scan_and_alert()
        if n:
            logger.info("[StopLoss] {} 個停損/停利提醒已推播", n)
    except Exception as e:
        logger.error("[StopLoss] scan job failed: {}", e)


async def _run_morning_report():
    if _morning_lock.locked():
        logger.info("[Scheduler] 早報推送已在執行中，跳過本次排程")
        return
    async with _morning_lock:
        try:
            from ..services.morning_report import push_morning_report
            await push_morning_report()
        except Exception as e:
            logger.error(f"Morning report job failed: {e}")
            await _push_failure_alert("早報推送 (morning_report)", e)


async def _run_weekly_report():
    if _weekly_lock.locked():
        logger.info("[Scheduler] 週報推送已在執行中，跳過本次排程")
        return
    async with _weekly_lock:
        try:
            from ..services.weekly_report import push_weekly_report
            await push_weekly_report()
        except Exception as e:
            logger.error(f"Weekly report job failed: {e}")


async def _run_scraper():
    try:
        from scraper.news_scraper import scrape_all
        await scrape_all()
    except Exception as e:
        logger.error(f"Scraper job failed: {e}")


async def _check_alerts():
    try:
        from .alert_checker import check_all_alerts
        await check_all_alerts()
    except Exception as e:
        logger.error(f"Alert check failed: {e}")


async def _run_monthly_report():
    try:
        from ..services.monthly_report import push_monthly_reports
        await push_monthly_reports()
    except Exception as e:
        logger.error(f"Monthly report job failed: {e}")


async def _refresh_dividends():
    try:
        from ..services.dividend_service import sync_to_db
        n = await sync_to_db()
        logger.info(f"Dividend data refreshed: {n} new records")
    except Exception as e:
        logger.error(f"Dividend refresh failed: {e}")


async def _scan_dividend_reminders():
    """08:15 每日掃描：持股 7天/1天 前除權息 → 推播 LINE"""
    try:
        from ..services.dividend_service import scan_dividend_reminders
        n = await scan_dividend_reminders()
        if n:
            logger.info("[Dividend] {} 筆除權息提醒已推播", n)
    except Exception as e:
        logger.error(f"[Dividend] scan_dividend_reminders failed: {e}")


async def _check_market_anomaly():
    try:
        from ..services.market_anomaly_service import check_market_anomaly, push_anomaly_alert
        anomaly = await check_market_anomaly()
        if anomaly and anomaly.get("has_anomaly"):
            await push_anomaly_alert(anomaly)
    except Exception as e:
        logger.error(f"Market anomaly check failed: {e}")


async def _snapshot_performance():
    try:
        from ..services.performance_service import snapshot_all_users
        await snapshot_all_users()
    except Exception as e:
        logger.error(f"Performance snapshot failed: {e}")


async def _push_weekly_picks():
    try:
        from ..services.stock_pick_service import push_weekly_picks
        await push_weekly_picks()
    except Exception as e:
        logger.error(f"Weekly picks push failed: {e}")


async def _check_earnings_reminders():
    try:
        from ..services.earnings_service import (
            check_and_push_reminders, sync_portfolio_reminders,
        )
        from ..models.models import Subscriber
        from ..models.database import AsyncSessionLocal
        from sqlalchemy import select

        # 先同步所有訂閱者的持股財報提醒（確保新持股也有提醒記錄）
        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber))
            subs = r.scalars().all()
        for sub in subs:
            try:
                await sync_portfolio_reminders(sub.line_user_id)
            except Exception as e:
                logger.warning(f"[earnings] sync {sub.line_user_id} failed: {e}")

        await check_and_push_reminders()
    except Exception as e:
        logger.error(f"Earnings reminder check failed: {e}")


async def _check_watchlist_triggers():
    try:
        from .alert_checker import check_watchlist_triggers
        await check_watchlist_triggers()
    except Exception as e:
        logger.error(f"Watchlist trigger check failed: {e}")


async def _run_agent_a():
    try:
        from ..services.data_pipeline import run_daily_pipeline
        await run_daily_pipeline(trigger_scoring=False)
    except Exception as e:
        logger.error(f"Agent A (pipeline) failed: {e}")
        await _push_failure_alert("資料管線 Agent A (data_pipeline)", e)


async def _run_agent_b():
    try:
        from ..services.score_updater import run_score_update
        await run_score_update()
    except Exception as e:
        logger.error(f"Agent B (scoring) failed: {e}")
        await _push_failure_alert("評分引擎 Agent B (score_updater)", e)


async def _run_agent_c():
    try:
        from ..services.ai_decision_agent import run_ai_decision
        await run_ai_decision()
    except Exception as e:
        logger.error(f"Agent C (decision) failed: {e}")
        await _push_failure_alert("決策代理 Agent C (ai_decision_agent)", e)


async def _run_industry_sentiment():
    try:
        from ..services.industry_sentiment import run_all_industries
        await run_all_industries()
    except Exception as e:
        logger.error(f"Industry sentiment failed: {e}")


async def _backfill_recommendation_prices():
    try:
        from ..services.recommendation_tracker import backfill_prices
        await backfill_prices()
    except Exception as e:
        logger.error(f"Recommendation backfill failed: {e}")


async def _adjust_scoring_weights():
    try:
        from ..services.recommendation_tracker import adjust_weights
        await adjust_weights()
    except Exception as e:
        logger.error(f"Weight adjustment failed: {e}")


async def _push_smart_money():
    try:
        from ..services.broker_tracker import push_smart_money_alerts
        await push_smart_money_alerts()
    except Exception as e:
        logger.error(f"Smart money push failed: {e}")


async def _update_broker_data():
    """每日 19:00 — 自選股分點資料批次更新 + 聰明錢連買警示"""
    try:
        from ..models.models import Watchlist, Portfolio
        from sqlalchemy import select as sa_select

        # 取得需要更新的股票：自選股 + 持倉
        codes: set[str] = set()
        async with AsyncSessionLocal() as db:
            for model in (Watchlist, Portfolio):
                r = await db.execute(sa_select(model.stock_code).distinct())
                codes.update(row[0] for row in r.all() if row[0])

        if not codes:
            logger.info("[Broker] 無自選股/持倉，跳過分點更新")
            return

        from ..services.broker_tracker import fetch_bulk_broker_data, push_consecutive_buy_alerts
        updated = await fetch_bulk_broker_data(list(codes)[:30], days=10)
        logger.info(f"[Broker] 分點資料更新完成：{updated}/{len(codes)} 檔")

        await push_consecutive_buy_alerts()
    except Exception as e:
        logger.error(f"[Broker] broker_data_update failed: {e}")


async def _push_daily_advice():
    try:
        from ..services.ai_trading_advisor import generate_daily_trading_advice
        from ..models.models import Subscriber
        from sqlalchemy import select
        from ..services.morning_report import _push_to_users
        advice = await generate_daily_trading_advice()
        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if subs:
            await _push_to_users([s.line_user_id for s in subs], advice)
            logger.info(f"Daily advice pushed to {len(subs)} subscribers")
    except Exception as e:
        logger.error(f"Daily advice push failed: {e}")


async def _auto_adjust_feature_weights():
    try:
        from backtest.feedback_engine import auto_adjust_feature_weights
        await auto_adjust_feature_weights()
    except Exception as e:
        logger.error(f"Feature weight adjustment failed: {e}")


async def _push_morning_picks():
    """08:30 盤前：動能 + 全維度 選股圖推送"""
    try:
        import os
        from sqlalchemy import select
        from ..models.models import Subscriber
        from ..models.database import settings as cfg
        from backend.services.report_screener import async_run_screener, paginate
        from backend.services.generate_report_image import generate_report_image, push_report_image

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return
        user_ids = [s.line_user_id for s in subs]
        base_url = os.getenv("BASE_URL", "")

        for screen_type, label in [("momentum", "動能選股"), ("all", "全維度排名")]:
            rows = await async_run_screener(screen_type, limit=50)
            page_rows, total = paginate(rows, 1)
            path = generate_report_image(
                stocks=page_rows, group=f"盤前重點｜{label}",
                market_state=os.getenv("MARKET_STATE", "unknown"),
                page=1, total_pages=total,
            )
            if base_url:
                await push_report_image(path, user_ids, cfg.line_channel_access_token, base_url, alt_text=label)
            logger.info(f"[MorningPicks] {label} 推送 {len(user_ids)} 人")
    except Exception as e:
        logger.error(f"Morning picks push failed: {e}")


async def _push_friday_summary():
    """週五 15:00：本週績效 + 下週潛力股"""
    try:
        import os
        from sqlalchemy import select
        from ..models.models import Subscriber
        from ..models.database import settings as cfg
        from backend.services.report_screener import breakout_screener, value_screener, paginate
        from backend.services.generate_report_image import generate_report_image, push_report_image

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return
        user_ids = [s.line_user_id for s in subs]
        base_url = os.getenv("BASE_URL", "")

        for fn, label in [(breakout_screener, "下週潛力突破"), (value_screener, "存股精選")]:
            rows = fn()
            page_rows, total = paginate(rows, 1)
            path = generate_report_image(
                stocks=page_rows, group=f"週五精選｜{label}",
                market_state=os.getenv("MARKET_STATE", "unknown"),
            )
            if base_url:
                await push_report_image(path, user_ids, cfg.line_channel_access_token, base_url, alt_text=label)
            logger.info(f"[FridaySummary] {label} 推送 {len(user_ids)} 人")
    except Exception as e:
        logger.error(f"Friday summary push failed: {e}")


async def _push_group_report():
    """每日 19:30：產生族群連動選股表圖片 → 推送給所有訂閱者"""
    try:
        import os
        from sqlalchemy import select
        from ..models.models import Subscriber
        from ..models.database import settings as cfg
        from backend.services.generate_report_image import generate_and_push

        async with AsyncSessionLocal() as db:
            r = await db.execute(
                select(Subscriber).where(Subscriber.subscribed_morning == True)
            )
            subs = r.scalars().all()

        if not subs:
            logger.info("[GroupReport] 無訂閱者，略過推送")
            return

        user_ids = [s.line_user_id for s in subs]
        base_url  = os.getenv("BASE_URL", "")

        from backend.services.report_screener import async_run_screener, paginate
        from backend.services.generate_report_image import generate_report_image, push_report_image

        tasks = [
            ("ai",       "AI族群"),
            ("momentum", "動能選股"),
            ("chip",     "籌碼選股"),
        ]
        for screen_type, label in tasks:
            rows = await async_run_screener(screen_type, limit=50)
            page_rows, total = paginate(rows, 1)
            path = generate_report_image(
                stocks=page_rows, group=f"收盤後｜{label}",
                market_state=os.getenv("MARKET_STATE", "unknown"),
                page=1, total_pages=total,
            )
            if base_url:
                await push_report_image(path, user_ids, cfg.line_channel_access_token, base_url, alt_text=label)
            logger.info(f"[GroupReport] {label} 圖片: {path}, 推送 {len(user_ids)} 人")

    except Exception as e:
        logger.error(f"Group report push failed: {e}")


async def _push_portfolio_overlay():
    """每日 19:00 — 持倉健康報告推送給所有訂閱者"""
    try:
        from quant.portfolio_overlay import PortfolioOverlay
        from ..models.database import settings
        overlay = PortfolioOverlay()
        n = await overlay.push_all_subscribers(settings.line_channel_access_token)
        logger.info(f"[PortfolioOverlay] pushed to {n} subscribers")
    except Exception as e:
        logger.error(f"Portfolio overlay job failed: {e}")


async def _push_daily_decision():
    """每日 19:30 — 決策報告推送給所有訂閱者"""
    if _decision_lock.locked():
        logger.info("[Scheduler] 每日決策推送已在執行中，跳過本次排程")
        return
    async with _decision_lock:
        try:
            from quant.decision_engine import DecisionEngine
            from ..models.database import settings
            engine = DecisionEngine()
            n = await engine.push_all_subscribers(settings.line_channel_access_token)
            logger.info(f"[DecisionEngine] pushed to {n} subscribers")
        except Exception as e:
            logger.error(f"Daily decision job failed: {e}")
            await _push_failure_alert("每日決策報告 (decision_engine)", e)


# ── Alpha Pipeline 四段排程 ───────────────────────────────────────────────────

async def _run_pipeline_movers():
    """18:00 — Layer 1: 動能啟動掃描 + 資金流向"""
    try:
        from quant.movers_engine import MoversEngine
        engine  = MoversEngine()
        results = await engine.scan()
        if not results:
            results = engine.scan_mock(20)
        logger.info(f"[Pipeline 18:00] movers scan: {len(results)} 檔動能股")
    except Exception as e:
        logger.error(f"[Pipeline 18:00] movers failed: {e}")
    try:
        from quant.capital_flow_engine import CapitalFlowEngine
        from ..models.database import settings
        engine   = CapitalFlowEngine()
        snapshot = await engine.scan()
        logger.info(f"[Pipeline 18:00] capital flow: {snapshot.top_inflow_sector} 流入")
        if snapshot.rotation_warning:
            await engine.push_rotation_warning(snapshot, settings.line_channel_access_token)
    except Exception as e:
        logger.error(f"[Pipeline 18:00] capital_flow failed: {e}")


async def _run_pipeline_scanner_filter():
    """18:15 — Layer 2+3: 三層分類 + 六大過濾 + 族群輪動"""
    try:
        from quant.movers_engine import MoversEngine
        from quant.scanner_engine import ScannerEngine
        from quant.filter_engine import FilterEngine

        movers      = await MoversEngine().scan()
        if not movers:
            movers = MoversEngine().scan_mock(20)

        scan_result = ScannerEngine().classify(movers)
        all_recs    = scan_result.core + scan_result.medium + scan_result.satellite
        filter_res  = FilterEngine().filter(all_recs)
        passed      = filter_res["passed"]

        logger.info(
            "[Pipeline 18:15] scanner: core={} medium={} sat={} | filter pass={}",
            len(scan_result.core), len(scan_result.medium),
            len(scan_result.satellite), len(passed),
        )
    except Exception as e:
        logger.error(f"[Pipeline 18:15] scanner/filter failed: {e}")
    try:
        from quant.sector_rotation_engine import SectorRotationEngine
        engine    = SectorRotationEngine()
        strengths = await engine.scan()
        signal    = engine.detect_rotation(strengths)
        await engine.save_snapshot(strengths)
        logger.info("[Pipeline 18:15] sector: main={} rotation={}",
                    ",".join(signal.mainstream[:2]), signal.rotation_alert)
    except Exception as e:
        logger.error(f"[Pipeline 18:15] sector_rotation failed: {e}")


async def _run_pipeline_research():
    """18:30 — Layer 4: Research 自動核查 + Alpha 衰退檢查"""
    try:
        from quant.movers_engine import MoversEngine
        from quant.scanner_engine import ScannerEngine
        from quant.filter_engine import FilterEngine
        from quant.research_checklist import ResearchChecklist

        movers     = await MoversEngine().scan() or MoversEngine().scan_mock(20)
        scan_res   = ScannerEngine().classify(movers)
        all_recs   = scan_res.core + scan_res.medium + scan_res.satellite
        filter_res = FilterEngine().filter(all_recs)
        passed     = filter_res["passed"][:5]

        checker = ResearchChecklist()
        results = []
        for rec in passed:
            code = rec.stock_id if hasattr(rec, "stock_id") else rec.get("stock_id", "")
            r    = await checker.check(code)
            results.append(f"{code}:{r.overall}({r.auto_pass}/6)")

        logger.info("[Pipeline 18:30] research: {}", " ".join(results))
    except Exception as e:
        logger.error(f"[Pipeline 18:30] research failed: {e}")
    try:
        from quant.alpha_decay_engine import AlphaDecayEngine
        from quant.meta_alpha_engine import KNOWN_ALPHAS
        engine  = AlphaDecayEngine()
        dead    = []
        for alpha in KNOWN_ALPHAS:
            state   = await engine._load_state(alpha)
            history = state.get("ic_history", [])
            if history:
                health = await engine.update_ic(alpha, history[-1])
                if health.status == "DEAD":
                    dead.append(alpha)
        logger.info("[Pipeline 18:30] alpha_decay: {} dead factors={}",
                    len(dead), dead)
    except Exception as e:
        logger.error(f"[Pipeline 18:30] alpha_decay failed: {e}")


async def _run_pipeline_overlay_prep():
    """18:45 — Layer 5: Portfolio Overlay 預熱 + Conviction 批量計算"""
    try:
        from quant.portfolio_overlay import PortfolioOverlay
        from ..models.database import AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select

        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber))
            subs = r.scalars().all()

        overlay = PortfolioOverlay()
        total_signals = 0
        for sub in subs[:10]:
            uid = sub.line_user_id
            if uid:
                signals = await overlay.scan(uid)
                total_signals += len(signals)

        logger.info("[Pipeline 18:45] overlay prep: {} 檔持倉已掃描", total_signals)
    except Exception as e:
        logger.error(f"[Pipeline 18:45] overlay prep failed: {e}")
    try:
        from quant.conviction_engine import ConvictionEngine
        from quant.movers_engine import MoversEngine
        from quant.scanner_engine import ScannerEngine
        engine   = ConvictionEngine()
        movers   = await MoversEngine().scan() or MoversEngine().scan_mock(15)
        scan_res = ScannerEngine().classify(movers)
        all_recs = scan_res.core + scan_res.medium
        results  = engine.batch_compute([
            {"mover": m, "scan_rec": r, "research": None, "regime": {"regime": "UNKNOWN", "confidence": 0.5}}
            for m, r in zip(movers[:10], all_recs[:10])
        ])
        logger.info("[Pipeline 18:45] conviction: {} 檔達交易門檻", len(results))
    except Exception as e:
        logger.error(f"[Pipeline 18:45] conviction failed: {e}")


async def _run_youtube_morning_check():
    """每日 08:00 — 7大頻道新影片檢查+字幕分析+即時推播"""
    try:
        from ..services.youtube_analyst_push_service import run_morning_check
        result = await run_morning_check()
        logger.info(f"[Scheduler] youtube_morning_check: {result}")
    except Exception as e:
        logger.error(f"[Scheduler] youtube_morning_check failed: {e}")


async def _run_youtube_fetch():
    try:
        from ..services.youtube_alpha_engine import run_daily_fetch
        await run_daily_fetch()
    except Exception as e:
        logger.error(f"YouTube fetch failed: {e}")


async def _run_analyst_alert_check():
    try:
        from ..services.analyst_alert_engine import run_daily_alert_check
        await run_daily_alert_check()
    except Exception as e:
        logger.error(f"Analyst alert check failed: {e}")


async def _run_monthly_tier_update():
    try:
        from ..services.analyst_quality_engine import run_monthly_tier_update, generate_monthly_report
        from ..services.analyst_performance_engine import run_daily_performance_update
        await run_daily_performance_update()
        await run_monthly_tier_update()
        report = await generate_monthly_report()
        # 推送月度評比給所有訂閱者
        from ..models.database import AsyncSessionLocal, settings
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx
        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": report}],
                        client=c,
                        context="scheduler.monthly_tier",
                    )
                except Exception as e:
                    pass
        logger.info(f"[monthly_tier] pushed report to {len(subs)} subscribers")
    except Exception as e:
        logger.error(f"Monthly tier update failed: {e}")


async def _run_analyst_performance():
    try:
        from ..services.analyst_performance_engine import run_daily_performance_update
        from ..services.analyst_consensus_engine import run_daily_consensus
        from ..services.analyst_topic_engine import update_topics_from_calls
        await run_daily_performance_update()
        await run_daily_consensus()
        await update_topics_from_calls()
    except Exception as e:
        logger.error(f"Analyst performance update failed: {e}")


async def _push_analyst_consensus():
    if _analyst_lock.locked():
        logger.info("[Scheduler] 分析師共識推送已在執行中，跳過本次排程")
        return
    async with _analyst_lock:
        try:
            from ..services.analyst_heatmap import push_consensus_report
            await push_consensus_report()
        except Exception as e:
            logger.error(f"Analyst consensus push failed: {e}")


async def _push_autonomous_research():
    try:
        from ..services.autonomous_research import push_daily_research
        await push_daily_research()
    except Exception as e:
        logger.error(f"Autonomous research push failed: {e}")


async def _run_hedge_fund_agent():
    try:
        from ..services.hedge_fund_agent import run_agent_pipeline
        report = await run_agent_pipeline("system")
        logger.info(f"[HedgeFundAgent] decisions={len(report.decisions)} health={report.health_score}")
    except Exception as e:
        logger.error(f"Hedge fund agent run failed: {e}")


async def _push_agent_report():
    try:
        from ..services.hedge_fund_agent import push_agent_report
        await push_agent_report()
    except Exception as e:
        logger.error(f"Agent report push failed: {e}")


async def _push_smart_money_v2():
    try:
        from ..services.broker_tracker import push_smart_money_alerts
        await push_smart_money_alerts()
    except Exception as e:
        logger.error(f"Smart money v2 push failed: {e}")


async def _update_public_rankings():
    try:
        from ..services.public_portfolio_service import update_weekly_returns
        await update_weekly_returns()
        logger.info("[PublicRankings] weekly returns updated")
    except Exception as e:
        logger.error(f"Public rankings update failed: {e}")


async def _run_post_market_breadth():
    try:
        from ..services.market_breadth import run_breadth_check
        from ..services.rs_engine import get_top20, format_rs_ranking
        await run_breadth_check()
        records = get_top20()
        logger.info(f"[PostMarket] RS top={records[0].stock_id if records else 'N/A'}")
    except Exception as e:
        logger.error(f"Post-market breadth/RS failed: {e}")


async def _push_sector_heatmap():
    try:
        from ..services.sector_heatmap import push_heatmap
        await push_heatmap()
    except Exception as e:
        logger.error(f"Sector heatmap push failed: {e}")


async def _push_portfolio_manager():
    try:
        from ..services.portfolio_manager import push_daily_portfolio_advice
        await push_daily_portfolio_advice()
    except Exception as e:
        logger.error(f"Portfolio manager push failed: {e}")


async def _push_mistake_detector():
    try:
        from ..services.mistake_detector import push_weekly_mistake_reports
        await push_weekly_mistake_reports()
    except Exception as e:
        logger.error(f"Mistake detector push failed: {e}")


async def _push_ai_feed():
    try:
        from ..services.ai_feed import push_ai_feed
        await push_ai_feed()
    except Exception as e:
        logger.error(f"AI Feed push failed: {e}")


async def _run_smart_alert():
    try:
        from ..services.smart_alert_v2 import run_smart_alert_scan
        await run_smart_alert_scan()
    except Exception as e:
        logger.error(f"Smart Alert scan failed: {e}")


async def _run_event_alert_scan():
    try:
        from ..models.database import settings
        from ..services.event_alert_service import run_event_scan
        token = settings.line_channel_access_token if settings else ""
        await run_event_scan(token=token)
    except Exception as e:
        logger.error(f"Event Alert scan failed: {e}")


async def _push_watchlist_daily():
    try:
        from ..services.watchlist_monitor import push_daily_watchlist_reports
        await push_daily_watchlist_reports()
    except Exception as e:
        logger.error(f"Watchlist daily push failed: {e}")


async def _push_watchlist_morning():
    """08:45 — 盤前自選股狀態推送（含 RSI）"""
    try:
        from ..services.watchlist_monitor import push_daily_watchlist_reports
        await push_daily_watchlist_reports()
    except Exception as e:
        logger.error(f"Watchlist morning push failed: {e}")


async def _push_morning_sentiment():
    """08:47 — 盤前大盤情緒指數推送給所有訂閱者"""
    try:
        from ..services.market_sentiment import get_sentiment_score, format_sentiment
        from ..models.database import AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx
        from ..services.line_push import push_line_messages

        data = await get_sentiment_score()
        text = format_sentiment(data)
        qr = {"items": [
            {"type": "action", "action": {"type": "message", "label": "🔍 選股", "text": "/screen"}},
            {"type": "action", "action": {"type": "message", "label": "📋 自選股", "text": "/watchlist"}},
            {"type": "action", "action": {"type": "message", "label": "📈 大盤", "text": "/market"}},
        ]}

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return

        async with httpx.AsyncClient(timeout=20) as c:
            for sub in subs:
                await push_line_messages(sub.line_user_id, [{"type": "text", "text": text, "quickReply": qr}],
                                         client=c, context="morning_sentiment")
        logger.info(f"[morning_sentiment] pushed to {len(subs)} subscribers")
    except Exception as e:
        logger.error(f"Morning sentiment push failed: {e}")


async def _push_sector_strength():
    """15:05 — 盤後產業強度文字排行推送"""
    try:
        from ..services.sector_heatmap import fetch_sector_changes
        from ..models.database import AsyncSessionLocal, settings
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx
        from ..services.line_push import push_line_messages

        sector_chg = await fetch_sector_changes()
        if not sector_chg:
            return

        sorted_sectors = sorted(sector_chg.items(), key=lambda x: x[1], reverse=True)
        from datetime import datetime as _dt
        today = _dt.now().strftime("%m/%d")
        lines = [f"📊 產業強弱排行 {today}", "─" * 18]
        for i, (name, chg) in enumerate(sorted_sectors, 1):
            bar = "🔴" if chg >= 2 else ("🟠" if chg >= 0.5 else ("⚪" if chg > -0.5 else ("🟢" if chg > -2 else "🟣")))
            sign = "+" if chg >= 0 else ""
            lines.append(f"{bar} {i:2d}. {name:<6} {sign}{chg:.1f}%")
        text = "\n".join(lines)

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return

        qr = {"items": [
            {"type": "action", "action": {"type": "message", "label": "🔍 選股", "text": "/screen"}},
            {"type": "action", "action": {"type": "message", "label": "📈 大盤", "text": "/market"}},
            {"type": "action", "action": {"type": "message", "label": "🌡️ 熱力圖", "text": "/heatmap"}},
        ]}
        async with httpx.AsyncClient(timeout=20) as c:
            for sub in subs:
                await push_line_messages(sub.line_user_id, [{"type": "text", "text": text, "quickReply": qr}],
                                         client=c, context="sector_strength_push")
        logger.info(f"[sector_strength] pushed to {len(subs)} subscribers")
    except Exception as e:
        logger.error(f"Sector strength push failed: {e}")


async def _run_breadth_check():
    try:
        from ..services.market_breadth import run_breadth_check
        await run_breadth_check()
    except Exception as e:
        logger.error(f"Market breadth check failed: {e}")


async def _run_meta_alpha_weekly():
    """週五 18:30 — Meta Alpha 週排名 + 推送報告"""
    try:
        from quant.meta_alpha_engine import MetaAlphaEngine
        from ..models.database import settings
        engine = MetaAlphaEngine()
        await engine.push_weekly_report(settings.line_channel_access_token)
        logger.info("[MetaAlpha] weekly report pushed")
    except Exception as e:
        logger.error(f"[MetaAlpha] weekly report failed: {e}")


# ── 市場情報作戰系統 job handlers ────────────────────────────────────────────

async def _push_narrative_map():
    try:
        from quant.narrative_os import compute_narrative_heatmap
        from ..models.database import settings, AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx

        hm = await compute_narrative_heatmap()
        text = hm.format_line()

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return
        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": text}],
                        client=c,
                        context="scheduler.narrative",
                    )
                except Exception as e:
                    pass
        logger.info("[Narrative] pushed to {} subscribers", len(subs))
    except Exception as e:
        logger.error(f"Narrative map push failed: {e}")


async def _run_committee_batch():
    try:
        from quant.movers_engine import MoversEngine
        from agents.committee_engine import run_batch_committee

        movers = await MoversEngine().scan()
        if not movers:
            movers = MoversEngine().scan_mock(5)
        stocks = [{"stock_id": m.stock_id, "name": m.name, "sector": m.sector}
                  for m in movers[:3]]
        results = await run_batch_committee(stocks)
        buy_signals = [r for r in results if r.final_action in ("buy", "strong_buy")]
        logger.info("[Committee] batch: {} stocks, {} buy signals", len(results), len(buy_signals))
    except Exception as e:
        logger.error(f"Committee batch failed: {e}")


async def _run_self_learning_weights():
    try:
        from quant.self_learning_weight_engine import compute_weight_update
        report = await compute_weight_update()
        logger.info("[SelfLearn] weights updated: +{} -{} pause={}",
                    len(report.boosted_factors), len(report.decayed_factors),
                    len(report.disabled_factors))
    except Exception as e:
        logger.error(f"Self-learning weights failed: {e}")


async def _push_macro_weekly():
    try:
        from agents.macro_agent import generate_weekly_report
        from ..models.database import settings, AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx

        report = await generate_weekly_report()
        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return
        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": report}],
                        client=c,
                        context="scheduler.macro",
                    )
                except Exception as e:
                    pass
        logger.info("[Macro] weekly report pushed to {}", len(subs))
    except Exception as e:
        logger.error(f"Macro weekly push failed: {e}")


async def _run_sandbox_daily_eval():
    try:
        from backend.services.analyst_sandbox_engine import run_daily_sandbox_evaluation
        await run_daily_sandbox_evaluation()
    except Exception as e:
        logger.error(f"Sandbox daily eval failed: {e}")


async def _run_dna_weekly_update():
    try:
        from backend.services.analyst_dna_engine import run_weekly_dna_update
        await run_weekly_dna_update()
    except Exception as e:
        logger.error(f"DNA weekly update failed: {e}")


async def _run_system_health_check():
    """每 30 分鐘系統健康檢查"""
    try:
        from quant.system_health_dashboard import collect_health
        health = await collect_health()
        if health.overall_status == "red":
            logger.critical("[Health] system status RED: {}",
                            [m.name for m in health.modules if m.status == "red"])
    except Exception as e:
        logger.error(f"System health check failed: {e}")


async def _run_market_intel_scan():
    """15:30 — 市場週期/領先滯後/主題擴散/法人足跡掃描"""
    try:
        from quant.timeline_engine import run_market_timeline
        from quant.lead_lag_engine import run_lead_lag_scan
        from quant.theme_propagation_engine import run_theme_propagation
        from quant.institutional_footprint_engine import scan_institutional_footprint

        results_tl = await run_market_timeline()
        logger.info("[Intel 15:30] timeline: {} stocks scanned", len(results_tl))

        result_ll = await run_lead_lag_scan()
        logger.info("[Intel 15:30] lead_lag: {} triggered", len(result_ll.triggered_signals))

        results_theme = await run_theme_propagation()
        logger.info("[Intel 15:30] theme: top={} {:.0f}%",
                    results_theme[0].theme if results_theme else "N/A",
                    results_theme[0].total_score if results_theme else 0)

        results_fp = await scan_institutional_footprint()
        smart = sum(1 for r in results_fp if r.is_smart_money)
        logger.info("[Intel 15:30] footprint: {} smart money", smart)
    except Exception as e:
        logger.error(f"[Intel 15:30] market intel scan failed: {e}")


async def _run_drift_detection_job():
    """16:30 — 分析師觀點飄移偵測並推送高嚴重度警報"""
    try:
        from quant.analyst_drift_detector import get_drift_from_db
        from ..models.database import settings
        import httpx

        report = await get_drift_from_db()
        if not report.high_severity:
            logger.info("[drift 16:30] no high-severity drift alerts")
            return

        from ..models.database import AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select

        text = report.to_line_text()
        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()

        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": text}],
                        client=c,
                        context="scheduler.drift",
                    )
                except Exception as e:
                    pass
        logger.info("[drift 16:30] pushed {} alerts to {} subscribers",
                    len(report.high_severity), len(subs))
    except Exception as e:
        logger.error(f"[drift 16:30] drift detection failed: {e}")


async def _push_euphoria_stress():
    """17:00 — 計算過熱/壓力指數並推送"""
    try:
        from quant.euphoria_engine import compute_euphoria
        from quant.stress_engine import compute_stress
        from ..models.database import settings, AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx

        euphoria = await compute_euphoria()
        stress   = await compute_stress()

        text = (
            f"{euphoria.to_line_text()}\n\n"
            f"─────────────────\n\n"
            f"{stress.to_line_text()}"
        )

        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()

        if not subs:
            return

        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": text}],
                        client=c,
                        context="scheduler.euphoria_stress",
                    )
                except Exception as e:
                    pass
        logger.info("[intel 17:00] euphoria={:.1f} stress={:.1f} pushed to {}",
                    euphoria.euphoria_score, stress.stress_score, len(subs))
    except Exception as e:
        logger.error(f"[intel 17:00] euphoria/stress push failed: {e}")


async def _push_ai_debate():
    """20:30 — AI 多空辯論（今日重點個股）"""
    try:
        from quant.ai_debate_engine import run_ai_debate
        from quant.movers_engine import MoversEngine
        from ..models.database import settings, AsyncSessionLocal
        from ..models.models import Subscriber
        from sqlalchemy import select
        import httpx

        movers = await MoversEngine().scan()
        if not movers:
            movers = MoversEngine().scan_mock(5)

        target = movers[:2] if movers else []
        if not target:
            return

        texts = []
        for m in target:
            sid   = m.stock_id if hasattr(m, "stock_id") else m.get("stock_id", "")
            sname = m.name     if hasattr(m, "name")     else m.get("name", sid)
            result = await run_ai_debate(sid, sname)
            texts.append(result.to_line_text())

        full_text = "\n\n─────────────────\n\n".join(texts)

        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()

        if not subs:
            return

        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(
                        sub.line_user_id,
                        [{"type": "text", "text": full_text}],
                        client=c,
                        context="scheduler.ai_debate",
                    )
                except Exception as e:
                    pass
        logger.info("[intel 20:30] debate pushed {} stocks to {} subscribers",
                    len(target), len(subs))
    except Exception as e:
        logger.error(f"[intel 20:30] ai debate push failed: {e}")


async def _run_prediction_market_weekly():
    """週五 19:00 — 預測市場快照 + 過期命題自動結算"""
    try:
        from quant.prediction_market_engine import get_snapshot
        from datetime import datetime

        snapshot = await get_snapshot()

        expired = [p for p in snapshot.predictions if p.days_left <= 0]
        logger.info("[predict Fri19:00] active={} resolved={} expired_today={} acc={:.0f}%",
                    snapshot.total_active, snapshot.total_resolved,
                    len(expired), snapshot.accuracy_30d * 100)
    except Exception as e:
        logger.error(f"[predict Fri19:00] prediction market weekly failed: {e}")


async def _run_auto_improve():
    """每個交易日 07:00 — 自動掃描 Railway logs 並推送修復計劃"""
    try:
        from ..services.fix_engine import (
            fetch_railway_logs, parse_errors, analyze_with_claude,
            save_plan, format_plan_for_line,
        )
        from ..services.line_push import push_line_messages
        from ..models.database import settings
        import os

        api_key = settings.anthropic_api_key
        admin_uid = settings.admin_line_uid or os.getenv("ADMIN_LINE_UID", "")
        if not api_key or not admin_uid:
            logger.warning("[AutoImprove 07:00] ANTHROPIC_API_KEY 或 ADMIN_LINE_UID 未設定，跳過")
            return

        logs = await fetch_railway_logs(lines=600)
        if not logs:
            logger.info("[AutoImprove 07:00] 無可用 logs，跳過")
            return

        errors = parse_errors(logs)
        if not errors:
            logger.info("[AutoImprove 07:00] 未發現錯誤")
            return

        fixes = await analyze_with_claude(errors, api_key)
        if not fixes:
            logger.info("[AutoImprove 07:00] Claude 未產生修復方案")
            return

        save_plan(fixes, log_snippet=logs[-1000:])
        message = format_plan_for_line(fixes)
        await push_line_messages(admin_uid, [{"type": "text", "text": message}], timeout=15, context="auto_improve.scheduler")
        logger.info(f"[AutoImprove 07:00] 推送 {len(fixes)} 個修復方案給管理員")
    except Exception as e:
        logger.error(f"[AutoImprove 07:00] failed: {e}", exc_info=True)


async def _run_self_optimizer():
    """每個交易日 20:00 — 自我優化引擎"""
    try:
        from ..services.self_optimizer import run_self_optimizer
        summary = await run_self_optimizer()
        logger.info(f"[SelfOpt 20:00] 完成，{summary['changed_count']} 個模組調整，耗時 {summary['elapsed_sec']}s")
    except Exception as e:
        logger.error(f"[SelfOpt 20:00] failed: {e}", exc_info=True)


async def _push_investor_meetings():
    """每週一 08:10 — 本週法說會日曆推播"""
    try:
        from ..services.earnings_service import push_weekly_investor_meetings
        await push_weekly_investor_meetings()
        logger.info("[InvestorMeetings] weekly calendar pushed")
    except Exception as e:
        logger.error(f"Investor meetings push failed: {e}")


# ── 警報批次推送 ──────────────────────────────────────────────────────────────

async def _push_morning_alerts():
    """12:00 — 上午（09:00–12:00）警報整合推送，每人每日最多 2 次"""
    try:
        from .alert_checker import flush_alert_buffer
        n = await flush_alert_buffer(session="上午整合")
        logger.info(f"[Alert 12:00] pushed to {n} users")
    except Exception as e:
        logger.error(f"Morning alert flush failed: {e}")


async def _push_afternoon_alerts():
    """15:30 — 下午（12:00–15:30）警報整合推送，每人每日最多 2 次"""
    try:
        from .alert_checker import flush_alert_buffer
        n = await flush_alert_buffer(session="下午整合")
        logger.info(f"[Alert 15:30] pushed to {n} users")
    except Exception as e:
        logger.error(f"Afternoon alert flush failed: {e}")


# ── 新功能排程函式（功能 3 / 4 / 6）─────────────────────────────────────────

async def _push_opex_alert():
    """08:32 每日 — 台指選擇權結算日提醒（結算日前3天及當天推播）"""
    try:
        from ..services.opex_service import check_opex_alert
        from ..models.models import Subscriber
        from sqlalchemy import select

        msg_text = check_opex_alert()
        if not msg_text:
            return  # 非提醒日，靜默跳過

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return

        msg = [{"type": "text", "text": msg_text}]
        import httpx
        async with httpx.AsyncClient(timeout=20) as c:
            for sub in subs:
                try:
                    await push_line_messages(sub.line_user_id, msg, client=c, context="scheduler.opex_alert")
                except Exception as e:
                    logger.warning(f"[OPEX] push failed {sub.line_user_id[:8]}: {e}")

        logger.info(f"[OPEX] 結算日提醒已推播 {len(subs)} 人")
    except Exception as e:
        logger.error(f"[OPEX] job failed: {e}")


async def _push_chip_alerts():
    """15:32 每日 — 籌碼異動即時警報（投信轉向、外資爆量、融資暴增）"""
    try:
        from ..services.chip_alert_service import check_chip_alerts_async
        from ..models.models import Subscriber
        from sqlalchemy import select

        watch_list = ["2330", "2454", "0050", "2317", "2882", "3008"]
        alerts = await check_chip_alerts_async(watch_list)
        if not alerts:
            logger.info("[ChipAlert] 無異動，跳過推播")
            return

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return

        combined = "🚨 籌碼異動警報\n" + "=" * 20 + "\n\n" + "\n\n".join(alerts)
        msg = [{"type": "text", "text": combined[:4800]}]
        import httpx
        async with httpx.AsyncClient(timeout=20) as c:
            for sub in subs:
                try:
                    await push_line_messages(sub.line_user_id, msg, client=c, context="scheduler.chip_alert")
                except Exception as e:
                    logger.warning(f"[ChipAlert] push failed {sub.line_user_id[:8]}: {e}")

        logger.info(f"[ChipAlert] {len(alerts)} 個警報推播 {len(subs)} 人")
    except Exception as e:
        logger.error(f"[ChipAlert] job failed: {e}")


async def _push_daily_trade_plan():
    """08:35 每日 — 每日交易計畫（文字版：自選股+智慧選股各前3名，含進場/停損/目標）"""
    try:
        import asyncio, functools, os
        from datetime import date
        from ..models.models import Subscriber
        from sqlalchemy import select
        import yfinance as yf

        async with AsyncSessionLocal() as db:
            r = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
        if not subs:
            return

        today = date.today()
        loop  = asyncio.get_event_loop()

        # 自選股（核心持倉族群）
        watch_list  = ["2330", "2454", "0050", "2882", "2317"]
        # 智慧選股池（更廣泛）
        smart_pool  = ["3008", "2412", "1301", "2308", "2303", "2886", "6505", "2395", "3711"]

        from ..services.health_score_service import get_stock_health_score_sync

        def _score_stocks(codes):
            scored = []
            for c in codes:
                try:
                    txt = get_stock_health_score_sync(c)
                    # 取第一個「總分：XX」
                    import re
                    m = re.search(r"總分：(\d+)", txt)
                    sc = int(m.group(1)) if m else 50
                    # 取現價
                    ticker = yf.Ticker(f"{c}.TW")
                    df = ticker.history(period="2d")
                    close = round(float(df["Close"].iloc[-1]), 1) if not df.empty else 0.0
                    scored.append((sc, c, close))
                except Exception as e:
                    scored.append((50, c, 0.0))
            return sorted(scored, reverse=True)

        watch_scored = await loop.run_in_executor(None, functools.partial(_score_stocks, watch_list))
        smart_scored_all = await loop.run_in_executor(None, functools.partial(_score_stocks, smart_pool))
        top3_watch = watch_scored[:3]
        top3_smart = smart_scored_all[:3]

        # 大盤方向
        try:
            df0050 = yf.Ticker("0050.TW").history(period="10d")
            ma5_v  = float(df0050["Close"].rolling(5).mean().iloc[-1])
            now_v  = float(df0050["Close"].iloc[-1])
            if now_v > ma5_v * 1.005:
                mkt_dir, pos_pct = "📈 大盤偏多（0050站上5日均）", "七成"
            elif now_v < ma5_v * 0.995:
                mkt_dir, pos_pct = "📉 大盤偏空（0050跌破5日均）", "三成"
            else:
                mkt_dir, pos_pct = "➡️ 大盤震盪（0050貼近5日均）", "五成"
        except Exception as e:
            mkt_dir, pos_pct = "⚠️ 大盤方向無法判斷", "五成"

        # OPEX 提醒
        from ..services.opex_service import check_opex_alert
        opex_msg = check_opex_alert()

        def _stock_row(sc, code, close):
            if close <= 0:
                return f"\n{code}（健康分 {sc}）｜資料載入失敗\n"
            stop   = round(close * 0.97, 1)
            target = round(close * 1.05, 1)
            return (
                f"\n{code}（健康分 {sc}）\n"
                f"  現價：{close}｜進場：{close}\n"
                f"  停損：{stop}（-3%）｜目標：{target}（+5%）\n"
            )

        report = f"📋 今日交易計畫 {today}\n{'=' * 24}\n\n"
        if opex_msg:
            report += opex_msg + "\n\n"

        report += "⭐ 自選股前3名\n" + "─" * 24 + "\n"
        for sc, code, close in top3_watch:
            report += _stock_row(sc, code, close)

        report += "\n🤖 智慧選股前3名\n" + "─" * 24 + "\n"
        for sc, code, close in top3_smart:
            report += _stock_row(sc, code, close)

        report += (
            f"\n{'─' * 24}\n"
            f"🌐 大盤預期：{mkt_dir}\n"
            f"💼 建議倉位：{pos_pct}（依個人風險調整）\n\n"
            f"祝交易順利！🚀"
        )

        msg = [{"type": "text", "text": report[:4800]}]
        import httpx
        async with httpx.AsyncClient(timeout=30) as c:
            for sub in subs:
                try:
                    await push_line_messages(sub.line_user_id, msg, client=c, context="scheduler.daily_trade_plan")
                except Exception as e:
                    logger.warning(f"[TradePlan] push failed {sub.line_user_id[:8]}: {e}")

        logger.info(f"[TradePlan] 每日交易計畫已推播 {len(subs)} 人")
    except Exception as e:
        logger.error(f"[TradePlan] job failed: {e}")


async def _run_market_scan() -> None:
    """盤中市場掃描 — 每天 10:00、12:00、14:00"""
    try:
        from ..services.market_scan_service import push_scan_to_subscribers
        await push_scan_to_subscribers()
        logger.info("[Scheduler] market_scan done")
    except Exception as e:
        logger.error(f"[Scheduler] market_scan failed: {e}")
        await _push_failure_alert("market_scan", str(e))


async def _run_price_zone_alert() -> None:
    """股價警戒區間掃描 — 盤中每 30 分鐘"""
    try:
        from ..services.price_alert_zone_service import scan_and_alert
        n = await scan_and_alert()
        if n:
            logger.info(f"[Scheduler] price_zone_alert: pushed {n}")
    except Exception as e:
        logger.error(f"[Scheduler] price_zone_alert failed: {e}")


async def _run_conference_reminder() -> None:
    """法說會提醒推播 — 每日 08:05"""
    try:
        from ..services.conference_service import check_and_push_reminders
        n = await check_and_push_reminders()
        if n:
            logger.info(f"[Scheduler] conference_reminder: pushed {n}")
    except Exception as e:
        logger.error(f"[Scheduler] conference_reminder failed: {e}")


async def _run_weekly_rating_update() -> None:
    """自選股週度評級更新 — 每週一 07:30"""
    try:
        from ..services.stock_rating_service import update_watchlist_ratings
        from ..services.line_push import push_to_user
        from ..services.stock_favorites import get_all_user_ids
        from ..services.stock_rating_service import format_rating_report

        # 取得所有活躍用戶
        try:
            uids = await get_all_user_ids()
        except Exception as e:
            uids = []

        updated = 0
        for uid in uids[:50]:  # 最多 50 個用戶
            try:
                ratings = await update_watchlist_ratings(uid)
                if ratings:
                    # 只推播評級改變為強力買進/賣出的股票
                    alerts = [r for r in ratings
                              if r.get("rating") in ("強力買進", "賣出")]
                    if alerts:
                        lines = ["📊 週度評級更新", "─" * 20, ""]
                        for r in alerts[:5]:
                            lines.append(
                                f"{r['icon']} {r['code']} {r['name']}  "
                                f"【{r['rating']}】 {r['composite']:.0f}分"
                            )
                        lines += ["", "輸入 /rating 代碼 查看詳細分析"]
                        await push_to_user(uid, "\n".join(lines))
                        updated += 1
            except Exception as e:
                logger.debug(f"[weekly_rating] uid={uid}: {e}")

        logger.info(f"[Scheduler] weekly_rating_update done, alerted {updated} users")
    except Exception as e:
        logger.error(f"[Scheduler] weekly_rating_update failed: {e}")


async def _run_black_swan_alert() -> None:
    """黑天鵝預警掃描 — 每日 08:30、10:30、13:30"""
    try:
        from ..services.black_swan_service import check_and_push_alert
        n = await check_and_push_alert()
        if n:
            logger.info(f"[Scheduler] black_swan_alert: pushed {n}")
    except Exception as e:
        logger.error(f"[Scheduler] black_swan_alert failed: {e}")


async def _run_vix_alert() -> None:
    """VIX 突破 30 時推播警告 — 盤中每小時"""
    try:
        from ..services.vix_service import get_vix_data, format_vix_report
        from ..services.line_push import push_to_admin
        data = await get_vix_data()
        us_vix = data.get("us_vix", {}).get("value", 0)
        if us_vix >= 30:
            report = format_vix_report(data)
            await push_to_admin(f"😱 VIX 突破 30！恐慌指數警報\n\n{report[:2000]}")
            logger.info(f"[Scheduler] vix_alert: VIX={us_vix}")
    except Exception as e:
        logger.error(f"[Scheduler] vix_alert failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# 第四批排程 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_ai_contest_pick() -> None:
    """AI 選股競賽 — 週一早晨選股"""
    try:
        from ..services.ai_contest_service import get_or_create_contest, format_contest_report
        from ..services.line_push import push_to_admin
        data   = await get_or_create_contest()
        report = format_contest_report(data)
        await push_to_admin(f"🤖 本週 AI 選股競賽開賽！\n\n{report[:2000]}")
        logger.info("[Scheduler] ai_contest_pick done")
    except Exception as e:
        logger.error(f"[Scheduler] ai_contest_pick failed: {e}")


async def _run_ai_contest_score() -> None:
    """AI 選股競賽 — 週五評分"""
    try:
        from ..services.ai_contest_service import score_and_update_results, format_contest_report
        from ..services.line_push import push_to_admin
        data   = await score_and_update_results()
        report = format_contest_report(data)
        await push_to_admin(f"🏆 本週 AI 競賽結果出爐！\n\n{report[:2000]}")
        logger.info("[Scheduler] ai_contest_score done")
    except Exception as e:
        logger.error(f"[Scheduler] ai_contest_score failed: {e}")


async def _run_industry_news_morning() -> None:
    """產業新聞早報推播 — 週一至五 08:20"""
    try:
        from ..services.industry_news_service import push_daily_industry_summary
        pushed = await push_daily_industry_summary()
        logger.info(f"[Scheduler] industry_news_morning: pushed {pushed}")
    except Exception as e:
        logger.error(f"[Scheduler] industry_news_morning failed: {e}")


async def _run_monthly_report_check() -> None:
    """每月底最後交易日推播月報"""
    try:
        from ..services.monthly_report_service import (
            is_last_trading_day_of_month, push_monthly_report
        )
        if is_last_trading_day_of_month():
            ok = await push_monthly_report()
            logger.info(f"[Scheduler] monthly_report pushed: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] monthly_report_check failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# 第五批排程 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_premarket_brief() -> None:
    """開盤前增強簡報 — 週一至五 08:10"""
    try:
        from ..services.premarket_brief_service import push_premarket_brief
        ok = await push_premarket_brief()
        logger.info(f"[Scheduler] premarket_brief: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] premarket_brief failed: {e}")


async def _run_dashboard_snapshot() -> None:
    """多空儀表板快照 — 盤中每 30 分鐘（異常時推播）"""
    try:
        from ..services.dashboard_service import get_dashboard, format_dashboard_report
        from ..services.line_push import push_to_admin
        data  = await get_dashboard()
        score = data.get("score", 50)
        # Only push on extreme readings
        if score >= 80 or score <= 20:
            report = format_dashboard_report(data)
            grade  = data.get("grade", "")
            await push_to_admin(f"⚡ 多空極值警報【{grade}，{score}分】\n\n{report[:2000]}")
            logger.info(f"[Scheduler] dashboard_snapshot: score={score}")
    except Exception as e:
        logger.error(f"[Scheduler] dashboard_snapshot failed: {e}")


_pcr_alerted = {"date": None}


async def _run_pcr_alert() -> None:
    """PCR 極值警報 — 每小時"""
    try:
        from ..services.pcr_service import get_pcr_data, format_pcr_report
        from ..services.line_push import push_to_admin
        data = await get_pcr_data()
        pcr  = data.get("pcr", 1.0)
        if (pcr >= 1.5 or pcr <= 0.6) and data.get("date") != _pcr_alerted["date"]:      # 一天一筆資料，只提醒一次
            report = format_pcr_report(data)
            tag = "市場極度悲觀" if pcr >= 1.5 else "市場過度樂觀"
            if not await push_to_admin(f"📊 PCR 警報！{tag}（PCR={pcr:.3f}）\n\n{report[:2000]}"):
                return
            _pcr_alerted["date"] = data.get("date")                                    # 送成功才記
            logger.info(f"[Scheduler] pcr_alert: PCR={pcr}")
    except Exception as e:
        logger.error(f"[Scheduler] pcr_alert failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# 第六批排程 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_inst_detail_push() -> None:
    """盤後法人明細推播 — 每日 15:30"""
    try:
        from ..services.institutional_detail_service import push_daily_institutional
        ok = await push_daily_institutional()
        logger.info(f"[Scheduler] inst_detail_push: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] inst_detail_push failed: {e}")


async def _run_margin_alert() -> None:
    """全市場融資槓桿警報 — 每日 16:00（使用率 >= 70% 推播）"""
    try:
        from ..services.margin_tracker_service import (
            get_margin_tracker, format_margin_tracker_report
        )
        from ..services.line_push import push_to_admin
        data  = await get_margin_tracker()
        usage = data.get("margin", {}).get("usage_pct", 0)
        if usage >= 70:
            report = format_margin_tracker_report(data)
            await push_to_admin(f"⚠️ 融資使用率警報！{usage:.1f}%（>=70%）\n\n{report[:2000]}")
            logger.info(f"[Scheduler] margin_alert: usage={usage:.1f}%")
    except Exception as e:
        logger.error(f"[Scheduler] margin_alert failed: {e}")


async def _run_weekplan_push() -> None:
    """週策略報告 — 每週日 20:00 推播"""
    try:
        from ..services.weekplan_service import push_weekplan_to_all
        await push_weekplan_to_all()
        logger.info("[Scheduler] weekplan_push: done")
    except Exception as e:
        logger.error(f"[Scheduler] weekplan_push failed: {e}")


async def _run_midday_push() -> None:
    """盤中即時解說 — 10:30 / 13:00 推播"""
    try:
        from ..services.midday_service import push_midday_to_all
        await push_midday_to_all()
        logger.info("[Scheduler] midday_push: done")
    except Exception as e:
        logger.error(f"[Scheduler] midday_push failed: {e}")


async def _run_techrating_update() -> None:
    """技術評級每日更新 — 15:30 收盤後"""
    try:
        from ..services.techrating_service import update_watchlist_ratings
        result = await update_watchlist_ratings()
        logger.info(f"[Scheduler] techrating_update: {result}")
    except Exception as e:
        logger.error(f"[Scheduler] techrating_update failed: {e}")


async def _run_breaking_news_push() -> None:
    """即時重大新聞推播 — 每30分鐘，只推播評分>=0.80且尚未推播的新聞"""
    try:
        from ..services.breaking_news_service import push_breaking_news
        pushed = await push_breaking_news()
        if pushed:
            logger.info(f"[Scheduler] breaking_news_push: {pushed} items pushed")
    except Exception as e:
        logger.error(f"[Scheduler] breaking_news_push failed: {e}")


async def _run_ailearn_check() -> None:
    """AI學習結果追蹤 — 每日07:00，更新已到期的預測結果"""
    try:
        from ..services.ailearn_service import check_and_update_results
        updated = await check_and_update_results()
        logger.info(f"[Scheduler] ailearn_check: {updated} predictions updated")
    except Exception as e:
        logger.error(f"[Scheduler] ailearn_check failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# Batch 11 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_daily_qa_push() -> None:
    """每日投資問答推播 — 每日 08:00"""
    try:
        from ..services.daily_qa_service import push_daily_qa
        ok = await push_daily_qa()
        logger.info(f"[Scheduler] daily_qa_push: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] daily_qa_push failed: {e}")


async def _run_wisdom_push() -> None:
    """每日投資智慧推播 — 每日 08:05"""
    try:
        from ..services.wisdom_service import push_wisdom_to_admin
        ok = await push_wisdom_to_admin()
        logger.info(f"[Scheduler] wisdom_push: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] wisdom_push failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# Batch 12 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_weekly_picks_push() -> None:
    """每週精選報告 — 每週五 15:30"""
    try:
        from ..services.weekly_picks_service import push_weekly_picks
        ok = await push_weekly_picks()
        logger.info(f"[Scheduler] weekly_picks_push: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] weekly_picks_push failed: {e}")


async def _run_pair_monitor_alerts() -> None:
    """配對監控警報 — 盤中 10:00 / 13:00"""
    try:
        from ..services.pair_monitor_service import check_pair_alerts
        from ..services.line_push import push_line_messages
        import os

        admin_uid = os.getenv("ADMIN_LINE_UID", "")
        if not admin_uid:
            return

        alerts = await check_pair_alerts(admin_uid)
        for alert in alerts:
            msg = (
                f"🔔 配對監控警報\n"
                f"{alert['code1']} vs {alert['code2']}\n"
                f"Z值：{alert['z']:+.2f}\n"
                f"{alert['signal']}\n"
                f"建議：{alert['suggestion']}"
            )
            await push_line_messages(
                admin_uid,
                [{"type": "text", "text": msg}],
                context="pair_monitor.alert",
            )
        if alerts:
            logger.info(f"[Scheduler] pair_monitor_alerts: {len(alerts)} alerts sent")
    except Exception as e:
        logger.error(f"[Scheduler] pair_monitor_alerts failed: {e}")


async def _run_system_health_check() -> None:
    """系統健康定時檢查 — 每日 06:00"""
    try:
        from ..services.system_status_service import push_alert_if_unhealthy
        await push_alert_if_unhealthy()
        logger.info("[Scheduler] system_health_check: done")
    except Exception as e:
        logger.error(f"[Scheduler] system_health_check failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# Batch 13 runner functions
# ══════════════════════════════════════════════════════════════════════════════

async def _run_deep_review_push() -> None:
    """盤後深度覆盤 — 每日 16:30"""
    try:
        from ..services.market_review_service import push_daily_review
        ok = await push_daily_review()
        logger.info(f"[Scheduler] deep_review_push: {ok}")
    except Exception as e:
        logger.error(f"[Scheduler] deep_review_push failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# 新整合推播：精簡早報 + 收盤總結
# ══════════════════════════════════════════════════════════════════════════════

async def _run_compact_morning() -> None:
    """08:45 今日判斷（取代舊的精簡早報，LINE 用量不變）"""
    try:
        from ..services.daily_judgement import push_all
        await push_all()
    except Exception as e:
        logger.error(f"[Scheduler] daily judgement failed: {e}")
        await _push_failure_alert("今日判斷 (08:45)", e)


async def _run_closing_summary() -> None:
    """15:00 收盤總結：自選股表現 + 法人動向 + 明日注意"""
    try:
        from ..services.closing_summary_service import push_closing_summary_all
        await push_closing_summary_all()
        logger.info("[Scheduler] closing_summary done")
    except Exception as e:
        logger.error(f"[Scheduler] closing_summary failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# /notify 動態開關支援
# ══════════════════════════════════════════════════════════════════════════════

# 所有可恢復的推播任務規格（job_id → (func_name, trigger_kwargs)）
# 僅列出「已在 start_scheduler 中定義過」的任務
_NOTIFY_JOB_SPECS: dict[str, tuple] = {
    "morning_report":           (_run_morning_report,          {"day_of_week": "mon-fri", "hour": 8,  "minute": 30}),
    "weekly_report":            (_run_weekly_report,           {"day_of_week": "fri",     "hour": 14, "minute": 30}),
    "industry_news_morning":    (_run_industry_news_morning,   {"day_of_week": "mon-fri", "hour": 8,  "minute": 20}),
    "premarket_brief":          (_run_premarket_brief,         {"day_of_week": "mon-fri", "hour": 8,  "minute": 10}),
    "daily_trade_plan":         (_push_daily_trade_plan,       {"day_of_week": "mon-fri", "hour": 8,  "minute": 35}),
    "daily_qa_push":            (_run_daily_qa_push,           {"hour": 8,  "minute": 0}),
    "wisdom_push":              (_run_wisdom_push,             {"hour": 8,  "minute": 5}),
    "conference_reminder":      (_run_conference_reminder,     {"day_of_week": "mon-fri", "hour": 8,  "minute": 5}),
    "opex_alert":               (_push_opex_alert,             {"day_of_week": "mon-fri", "hour": 8,  "minute": 32}),
    "ai_feed":                  (_push_ai_feed,                {"day_of_week": "mon-fri", "hour": 8,  "minute": 31}),
    "earnings_reminder":        (_check_earnings_reminders,    {"day_of_week": "mon-fri", "hour": 8,  "minute": 15}),
    "macro_weekly":             (_push_macro_weekly,           {"day_of_week": "mon",     "hour": 8,  "minute": 5}),
    "investor_meetings_weekly": (_push_investor_meetings,      {"day_of_week": "mon",     "hour": 8,  "minute": 10}),
    "morning_picks":            (_push_morning_picks,          {"day_of_week": "mon-fri", "hour": 8,  "minute": 30}),
    "market_scan":              (_run_market_scan,             {"day_of_week": "mon-fri", "hour": "10,12,14", "minute": 0}),
    "black_swan_alert":         (_run_black_swan_alert,        {"day_of_week": "mon-fri", "hour": "8,10,13",  "minute": 30}),
    "vix_alert":                (_run_vix_alert,               {"day_of_week": "mon-fri", "hour": "9-15", "minute": 0}),
    "midday_push_1030":         (_run_midday_push,             {"day_of_week": "mon-fri", "hour": 10, "minute": 30}),
    "midday_push_1300":         (_run_midday_push,             {"day_of_week": "mon-fri", "hour": 13, "minute": 0}),
    "smart_alert_v2":           (_run_smart_alert,             {"day_of_week": "mon-fri", "hour": "9-13", "minute": "*/30"}),
    "breaking_news_push":       (_run_breaking_news_push,      {"hour": "9-21", "minute": "*/30"}),
    "chip_alerts":              (_push_chip_alerts,            {"day_of_week": "mon-fri", "hour": 15, "minute": 32}),
    "sector_strength_push":     (_push_sector_strength,        {"day_of_week": "mon-fri", "hour": 15, "minute": 5}),
    "inst_detail_push":         (_run_inst_detail_push,        {"day_of_week": "mon-fri", "hour": 15, "minute": 30}),
    "margin_alert":             (_run_margin_alert,            {"day_of_week": "mon-fri", "hour": 16, "minute": 0}),
    "deep_review_push":         (_run_deep_review_push,        {"day_of_week": "mon-fri", "hour": 16, "minute": 30}),
    "smart_money":              (_push_smart_money,            {"day_of_week": "mon-fri", "hour": 18, "minute": 30}),
    "sector_heatmap":           (_push_sector_heatmap,         {"day_of_week": "mon-fri", "hour": 18, "minute": 30}),
    "smart_money_v2":           (_push_smart_money_v2,         {"day_of_week": "mon-fri", "hour": 19, "minute": 0}),
    "watchlist_daily":          (_push_watchlist_daily,        {"day_of_week": "mon-fri", "hour": 19, "minute": 0}),
    "portfolio_overlay":        (_push_portfolio_overlay,      {"day_of_week": "mon-fri", "hour": 19, "minute": 0}),
    "daily_advice":             (_push_daily_advice,           {"day_of_week": "mon-fri", "hour": 19, "minute": 30}),
    "daily_decision":           (_push_daily_decision,         {"day_of_week": "mon-fri", "hour": 19, "minute": 30}),
    "group_report":             (_push_group_report,           {"day_of_week": "mon-fri", "hour": 19, "minute": 30}),
    "portfolio_manager_advice": (_push_portfolio_manager,      {"day_of_week": "mon-fri", "hour": 19, "minute": 30}),
    "agent_report":             (_push_agent_report,           {"day_of_week": "mon-fri", "hour": 19, "minute": 30}),
    "analyst_consensus_push":   (_push_analyst_consensus,      {"day_of_week": "mon-fri", "hour": 20, "minute": 0}),
    "narrative_map_push":       (_push_narrative_map,          {"day_of_week": "mon-fri", "hour": 20, "minute": 0}),
    "ai_debate_push":           (_push_ai_debate,              {"day_of_week": "mon-fri", "hour": 20, "minute": 30}),
    "diary_report":             (_push_diary_report,           {"day_of_week": "mon-fri", "hour": 21, "minute": 0}),
    "weekly_picks":             (_push_weekly_picks,           {"day_of_week": "fri",     "hour": 15, "minute": 0}),
    "friday_summary":           (_push_friday_summary,         {"day_of_week": "fri",     "hour": 15, "minute": 0}),
    "weekly_picks_push":        (_run_weekly_picks_push,       {"day_of_week": "fri",     "hour": 15, "minute": 30}),
    "weekplan_push":            (_run_weekplan_push,           {"day_of_week": "sun",     "hour": 20, "minute": 0}),
    "euphoria_stress_push":     (_push_euphoria_stress,        {"day_of_week": "mon-fri", "hour": 17, "minute": 0}),
    "autonomous_research":      (_push_autonomous_research,    {"day_of_week": "mon-fri", "hour": 17, "minute": 30}),
    "mistake_detector_weekly":  (_push_mistake_detector,       {"day_of_week": "fri",     "hour": 18, "minute": 0}),
}


def toggle_notify_job(job_id: str, enable: bool) -> bool:
    """動態啟用或停用推播任務。回傳是否成功。"""
    sched = get_scheduler()
    if sched is None:
        return False

    if not enable:
        if sched.get_job(job_id):
            sched.remove_job(job_id)
            logger.info(f"[notify] 已停用推播任務: {job_id}")
        return True

    # enable — 從 spec 重新加入
    spec = _NOTIFY_JOB_SPECS.get(job_id)
    if spec is None:
        logger.warning(f"[notify] 未知 job_id: {job_id}")
        return False

    func, trigger_kwargs = spec
    try:
        sched.add_job(
            func,
            CronTrigger(**trigger_kwargs, timezone="Asia/Taipei"),
            id=job_id, replace_existing=True,
        )
        logger.info(f"[notify] 已啟用推播任務: {job_id}")
        return True
    except Exception as e:
        logger.error(f"[notify] 啟用 {job_id} 失敗: {e}")
        return False

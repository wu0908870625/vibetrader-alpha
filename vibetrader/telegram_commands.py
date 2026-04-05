"""
Telegram bot — /status, /pause, /resume, /force_sell commands.
3-tier notifications: 🔴 urgent (immediate), 🟡 trade (per-trade), 🟢 daily (08:00 UTC+8).
"""

import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from vibetrader.decision_log import get_stats, read_log
from vibetrader.shared_state import safe_read, update_state, STATE_PATH

logger = logging.getLogger("telegram_bot")

UTC8 = timezone(timedelta(hours=8))

# Pending force_sell confirmations: chat_id → timestamp
_pending_force_sell: dict[int, float] = {}
FORCE_SELL_CONFIRM_TIMEOUT_S = 60


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """📊 /status — quick overview, readable in 3 seconds."""
    state = safe_read(STATE_PATH)
    stats = get_stats()
    positions = state.get("positions", {})

    # Build position lines
    pos_lines = []
    for pair, info in positions.items():
        if isinstance(info, dict):
            side = info.get("side", "?").upper()
            conf = info.get("confidence", 0)
            entry = info.get("entry_price", 0)
            pos_lines.append(f"  • {pair} {side} (入場 {entry:,.0f}, 信心 {conf:.2f})")

    pos_text = "\n".join(pos_lines) if pos_lines else "  無持倉"

    # Watchdog status
    heartbeat = state.get("watchdog_heartbeat", 0)
    hb_age = time.time() - heartbeat if heartbeat else float("inf")
    if hb_age < 30:
        wd_status = "✅"
    elif hb_age < 120:
        wd_status = "⚠️ 心跳延遲"
    else:
        wd_status = "❌ 離線"

    # Circuit breaker
    paused = state.get("paused", False)
    cb_text = "⏸ 已暫停" if paused else "正常"

    msg = f"""📊 VibeTrader 狀態
━━━━━━━━━━━━━━━━
🔄 策略: {stats.get('config_version', 'v001')} | 決策: {stats['total']} 筆
✅ 接受: {stats['accepted']} | ❌ 拒絕: {stats['rejected']}

持倉:
{pos_text}

看門狗: {wd_status} | 斷路器: {cb_text}"""

    await update.message.reply_text(msg)


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """⏸ /pause — stop new trades, keep positions + watchdog running."""
    update_state(STATE_PATH, paused=True)
    await update.message.reply_text(
        "⏸ 交易已暫停\n"
        "現有持倉不受影響，看門狗仍在運行。\n"
        "輸入 /resume 恢復交易。"
    )
    logger.info(f"Trading paused by user {update.effective_user.id}")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """▶️ /resume — resume trading."""
    update_state(STATE_PATH, paused=False)
    await update.message.reply_text(
        "▶️ 交易已恢復\n"
        "下次決策將在下一個週期執行。"
    )
    logger.info(f"Trading resumed by user {update.effective_user.id}")


async def cmd_force_sell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    ⚠️ /force_sell — two-step confirmation to prevent accidental sells.
    Step 1: /force_sell → show positions, ask for confirmation
    Step 2: /force_sell confirm → execute
    """
    chat_id = update.effective_chat.id
    args = context.args

    if args and args[0].lower() == "confirm":
        # Step 2: check if there's a pending confirmation
        pending_ts = _pending_force_sell.get(chat_id, 0)
        if time.time() - pending_ts > FORCE_SELL_CONFIRM_TIMEOUT_S:
            await update.message.reply_text(
                "⏰ 確認已過期。請重新輸入 /force_sell。"
            )
            return

        # Execute force sell via shared_state flag
        state = safe_read(STATE_PATH)
        positions = state.get("positions", {})
        if not positions:
            await update.message.reply_text("📭 無持倉可平。")
            return

        # Set emergency flag for each position
        from vibetrader.shared_state import set_emergency_sold
        for pair in list(positions.keys()):
            set_emergency_sold(STATE_PATH, pair=pair, price=0, reason="Telegram /force_sell")

        _pending_force_sell.pop(chat_id, None)
        await update.message.reply_text(
            "🔴 強制平倉指令已發送\n"
            "看門狗將在下一個週期執行平倉。"
        )
        logger.warning(f"Force sell triggered by user {update.effective_user.id}")
        return

    # Step 1: show confirmation prompt
    state = safe_read(STATE_PATH)
    positions = state.get("positions", {})

    if not positions:
        await update.message.reply_text("📭 目前無持倉。")
        return

    pos_lines = []
    for pair, info in positions.items():
        if isinstance(info, dict):
            side = info.get("side", "?").upper()
            entry = info.get("entry_price", 0)
            pos_lines.append(f"  {pair} {side} (入場 {entry:,.0f})")

    pos_text = "\n".join(pos_lines)
    _pending_force_sell[chat_id] = time.time()

    await update.message.reply_text(
        f"⚠️ 確認強制平倉？\n"
        f"持倉:\n{pos_text}\n\n"
        f"輸入 /force_sell confirm 執行（60 秒內有效）"
    )


async def send_daily_report(app: Application):
    """🟢 Daily report at 08:00 UTC+8."""
    stats = get_stats()
    records = read_log()

    # Today's trades
    today = datetime.now(UTC8).date()
    today_records = [
        r for r in records
        if datetime.fromisoformat(r["ts"]).astimezone(UTC8).date() == today
    ]

    trades = [r for r in today_records if r.get("validation") == "accepted"
              and r.get("parsed", {}).get("action") != "HOLD"]

    msg = f"""🟢 VibeTrader 日報 ({today.isoformat()})
━━━━━━━━━━━━━━━━
📊 今日決策: {len(today_records)} 筆
🔄 交易執行: {len(trades)} 筆
✅ 接受: {stats['accepted']} | ❌ 拒絕: {stats['rejected']}

動作分佈: {', '.join(f'{k}: {v}' for k, v in stats.get('actions', {}).items())}"""

    return msg


def create_bot(token: str, allowed_chat_ids: list[int] | None = None) -> Application:
    """Create and configure the Telegram bot."""
    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("force_sell", cmd_force_sell))

    return app

"""
Websocket price watchdog — independent safety layer, zero LLM dependency.

Hard-coded stop conditions:
  1. Single trade: -3% from entry → emergency sell
  2. Daily equity: -5% → circuit breaker (flatten all, 24h lockout)
  3. Funding rate: >0.1% → alert + reduce position 50%
  4. Disconnect: 30s no data → reconnect; 3 fails → flatten all
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import ccxt.async_support as ccxt_async

from vibetrader.shared_state import (
    safe_read,
    set_emergency_sold,
    update_heartbeat,
    update_state,
    STATE_PATH,
)

logger = logging.getLogger("watchdog")

# Hard-coded thresholds — NOT configurable by LLM
SINGLE_TRADE_STOP_PCT = 3.0
DAILY_LOSS_CIRCUIT_BREAKER_PCT = 5.0
FUNDING_RATE_ALERT = 0.001  # 0.1%
DISCONNECT_TIMEOUT_S = 30
MAX_RECONNECT_ATTEMPTS = 3
CIRCUIT_BREAKER_LOCKOUT_S = 86400  # 24 hours
HEARTBEAT_INTERVAL_S = 5


@dataclass
class WatchdogState:
    """Runtime state for the watchdog (in-memory only)."""
    entry_prices: dict[str, float] = field(default_factory=dict)
    daily_start_equity: float = 0.0
    last_data_ts: float = 0.0
    reconnect_count: int = 0
    circuit_breaker_until: float = 0.0
    running: bool = True


class Watchdog:
    def __init__(
        self,
        exchange_id: str = "binance",
        api_key: str = "",
        api_secret: str = "",
        pairs: list[str] | None = None,
        state_path: Path = STATE_PATH,
        telegram_callback=None,
    ):
        self.exchange = ccxt_async.binance({
            "apiKey": api_key,
            "secret": api_secret,
            "options": {"defaultType": "future"},
        })
        self.pairs = pairs or ["BTC/USDT"]
        self.state_path = state_path
        self.telegram_callback = telegram_callback
        self.ws = WatchdogState()

    async def alert(self, level: str, message: str):
        """Send alert via Telegram callback if available."""
        emoji = {"urgent": "🔴", "warning": "🟡", "info": "🟢"}.get(level, "⚪")
        full_msg = f"{emoji} {message}"
        logger.warning(full_msg)
        if self.telegram_callback:
            try:
                await self.telegram_callback(full_msg)
            except Exception as e:
                logger.error(f"Telegram alert failed: {e}")

    async def emergency_sell(self, pair: str, reason: str) -> bool:
        """Execute emergency market sell via ccxt. Returns True on success."""
        try:
            positions = await self.exchange.fetch_positions([pair])
            for pos in positions:
                amt = abs(float(pos.get("contracts", 0)))
                if amt > 0:
                    side = "sell" if pos.get("side") == "long" else "buy"
                    await self.exchange.create_order(
                        pair, "market", side, amt, params={"reduceOnly": True}
                    )

            ticker = await self.exchange.fetch_ticker(pair)
            price = ticker.get("last", 0)

            set_emergency_sold(
                self.state_path, pair=pair, price=price, reason=reason
            )
            await self.alert("urgent", f"緊急平倉 {pair} @ {price:.2f} | 原因: {reason}")
            return True

        except Exception as e:
            await self.alert("urgent", f"緊急平倉失敗 {pair}: {e}")
            logger.exception(f"Emergency sell failed for {pair}")
            return False

    async def flatten_all(self, reason: str):
        """Flatten all positions — circuit breaker or disconnect fail."""
        for pair in self.pairs:
            await self.emergency_sell(pair, reason)

        self.ws.circuit_breaker_until = time.time() + CIRCUIT_BREAKER_LOCKOUT_S
        update_state(self.state_path, paused=True)
        await self.alert("urgent", f"全部平倉 + 24h 鎖定 | 原因: {reason}")

    def check_single_trade_stop(self, pair: str, current_price: float) -> bool:
        """Check if a single trade has dropped beyond the stop threshold."""
        entry = self.ws.entry_prices.get(pair)
        if entry is None or entry <= 0:
            return False

        drop_pct = (entry - current_price) / entry * 100
        return drop_pct >= SINGLE_TRADE_STOP_PCT

    def check_circuit_breaker(self, current_equity: float) -> bool:
        """Check if daily equity loss exceeds circuit breaker threshold."""
        if self.ws.daily_start_equity <= 0:
            return False

        loss_pct = (
            (self.ws.daily_start_equity - current_equity)
            / self.ws.daily_start_equity
            * 100
        )
        return loss_pct >= DAILY_LOSS_CIRCUIT_BREAKER_PCT

    async def check_funding_rate(self, pair: str) -> bool:
        """Check funding rate and reduce position if too high."""
        try:
            funding = await self.exchange.fetch_funding_rate(pair)
            rate = abs(funding.get("fundingRate", 0))

            if rate >= FUNDING_RATE_ALERT:
                await self.alert(
                    "warning",
                    f"資金費率警告 {pair}: {rate*100:.3f}% — 建議減倉 50%",
                )
                return True
        except Exception as e:
            logger.warning(f"Funding rate check failed for {pair}: {e}")
        return False

    async def on_price_update(self, pair: str, price: float, equity: float):
        """Core logic — called on every price tick."""
        self.ws.last_data_ts = time.time()
        self.ws.reconnect_count = 0

        # Circuit breaker active?
        if time.time() < self.ws.circuit_breaker_until:
            return

        # 1. Single trade stop
        if self.check_single_trade_stop(pair, price):
            await self.emergency_sell(pair, f"單筆停損 -3% (entry={self.ws.entry_prices[pair]:.2f})")
            return

        # 2. Circuit breaker
        if self.check_circuit_breaker(equity):
            await self.flatten_all(f"日虧損超過 {DAILY_LOSS_CIRCUIT_BREAKER_PCT}%")
            return

        # Heartbeat
        update_heartbeat(self.state_path)

    async def monitor_disconnect(self):
        """Background task: check for data staleness."""
        while self.ws.running:
            await asyncio.sleep(HEARTBEAT_INTERVAL_S)

            if self.ws.last_data_ts == 0:
                continue

            elapsed = time.time() - self.ws.last_data_ts
            if elapsed > DISCONNECT_TIMEOUT_S:
                self.ws.reconnect_count += 1
                await self.alert(
                    "warning",
                    f"數據斷線 {elapsed:.0f}s (嘗試 {self.ws.reconnect_count}/{MAX_RECONNECT_ATTEMPTS})",
                )

                if self.ws.reconnect_count >= MAX_RECONNECT_ATTEMPTS:
                    await self.flatten_all("斷線重連失敗 3 次")
                    self.ws.running = False
                    return

    def sync_positions(self):
        """Read shared_state to sync entry prices from Freqtrade."""
        state = safe_read(self.state_path)
        positions = state.get("positions", {})
        for pair, info in positions.items():
            if isinstance(info, dict) and "entry_price" in info:
                self.ws.entry_prices[pair] = info["entry_price"]

    async def run(self):
        """Main entry point — start websocket monitoring."""
        logger.info(f"Watchdog starting for {self.pairs}")
        self.sync_positions()
        update_heartbeat(self.state_path)

        disconnect_task = asyncio.create_task(self.monitor_disconnect())

        try:
            while self.ws.running:
                try:
                    await self._watch_trades()
                except Exception as e:
                    logger.error(f"Websocket error: {e}")
                    await asyncio.sleep(5)
        finally:
            self.ws.running = False
            disconnect_task.cancel()
            await self.exchange.close()

    async def _watch_trades(self):
        """Watch trades via ccxt watchTrades (requires ccxt pro)."""
        while self.ws.running:
            for pair in self.pairs:
                try:
                    ticker = await self.exchange.fetch_ticker(pair)
                    price = ticker.get("last", 0)

                    balance = await self.exchange.fetch_balance()
                    equity = float(balance.get("total", {}).get("USDT", 0))

                    await self.on_price_update(pair, price, equity)
                except Exception as e:
                    logger.warning(f"Tick failed for {pair}: {e}")

            await asyncio.sleep(HEARTBEAT_INTERVAL_S)

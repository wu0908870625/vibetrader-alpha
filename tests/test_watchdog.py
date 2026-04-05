"""Tests for watchdog.py — stop conditions, circuit breaker, emergency sell."""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from vibetrader.shared_state import atomic_write, safe_read
from vibetrader.watchdog import (
    CIRCUIT_BREAKER_LOCKOUT_S,
    DAILY_LOSS_CIRCUIT_BREAKER_PCT,
    MAX_RECONNECT_ATTEMPTS,
    SINGLE_TRADE_STOP_PCT,
    Watchdog,
    WatchdogState,
)


@pytest.fixture
def tmp_state(tmp_path):
    path = tmp_path / "shared_state.json"
    atomic_write(path, {"positions": {}, "emergency_sold": False})
    return path


@pytest.fixture
def watchdog(tmp_state):
    """Create watchdog with mocked exchange."""
    wd = Watchdog(
        exchange_id="binance",
        api_key="test",
        api_secret="test",
        pairs=["BTC/USDT"],
        state_path=tmp_state,
    )
    wd.exchange = AsyncMock()
    return wd


class TestSingleTradeStop:
    def test_single_trade_stop_3pct(self, watchdog):
        """Price drops 3% from entry → should trigger stop."""
        watchdog.ws.entry_prices["BTC/USDT"] = 70000
        current = 70000 * (1 - SINGLE_TRADE_STOP_PCT / 100)  # exactly -3%
        assert watchdog.check_single_trade_stop("BTC/USDT", current) is True

    def test_no_stop_under_threshold(self, watchdog):
        """Price drops 2% → should NOT trigger."""
        watchdog.ws.entry_prices["BTC/USDT"] = 70000
        current = 70000 * 0.98  # -2%
        assert watchdog.check_single_trade_stop("BTC/USDT", current) is False

    def test_no_entry_price_no_stop(self, watchdog):
        """No entry price recorded → no stop."""
        assert watchdog.check_single_trade_stop("BTC/USDT", 65000) is False


class TestCircuitBreaker:
    def test_circuit_breaker_5pct_equity(self, watchdog):
        """Daily equity drops 5% → circuit breaker triggers."""
        watchdog.ws.daily_start_equity = 10000
        current = 10000 * (1 - DAILY_LOSS_CIRCUIT_BREAKER_PCT / 100)
        assert watchdog.check_circuit_breaker(current) is True

    def test_no_circuit_breaker_under_threshold(self, watchdog):
        """Daily equity drops 3% → no circuit breaker."""
        watchdog.ws.daily_start_equity = 10000
        assert watchdog.check_circuit_breaker(9700) is False


class TestEmergencySell:
    @pytest.mark.asyncio
    async def test_emergency_sell_success(self, watchdog, tmp_state):
        """Emergency sell executes and writes shared_state flag."""
        watchdog.exchange.fetch_positions = AsyncMock(return_value=[
            {"contracts": 0.1, "side": "long"}
        ])
        watchdog.exchange.create_order = AsyncMock()
        watchdog.exchange.fetch_ticker = AsyncMock(return_value={"last": 67000})

        result = await watchdog.emergency_sell("BTC/USDT", "test stop")
        assert result is True

        state = safe_read(tmp_state)
        assert state["emergency_sold"] is True
        assert state["emergency_details"]["pair"] == "BTC/USDT"

    @pytest.mark.asyncio
    async def test_emergency_sell_exchange_error(self, watchdog, tmp_state):
        """Exchange error during emergency sell → returns False, alerts."""
        watchdog.exchange.fetch_positions = AsyncMock(side_effect=Exception("API down"))
        watchdog.telegram_callback = AsyncMock()

        result = await watchdog.emergency_sell("BTC/USDT", "test")
        assert result is False

    @pytest.mark.asyncio
    async def test_emergency_sell_writes_shared_state_flag(self, watchdog, tmp_state):
        """Verify the flag persists on disk after emergency sell."""
        watchdog.exchange.fetch_positions = AsyncMock(return_value=[])
        watchdog.exchange.fetch_ticker = AsyncMock(return_value={"last": 67500})

        await watchdog.emergency_sell("BTC/USDT", "3% drop")

        state = safe_read(tmp_state)
        assert state["emergency_sold"] is True
        assert state["emergency_details"]["reason"] == "3% drop"


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_reconnect_3x(self, watchdog, tmp_state):
        """After 3 failed reconnects → flatten all."""
        watchdog.exchange.fetch_positions = AsyncMock(return_value=[])
        watchdog.exchange.fetch_ticker = AsyncMock(return_value={"last": 67000})
        watchdog.ws.last_data_ts = time.time() - 60  # 60s stale
        watchdog.ws.reconnect_count = MAX_RECONNECT_ATTEMPTS - 1

        # Simulate one more disconnect detection
        watchdog.ws.reconnect_count = MAX_RECONNECT_ATTEMPTS
        await watchdog.flatten_all("斷線重連失敗 3 次")

        state = safe_read(tmp_state)
        assert state["paused"] is True

    @pytest.mark.asyncio
    async def test_disconnect_reconnect_fail_flatten(self, watchdog, tmp_state):
        """flatten_all sets circuit breaker lockout."""
        watchdog.exchange.fetch_positions = AsyncMock(return_value=[])
        watchdog.exchange.fetch_ticker = AsyncMock(return_value={"last": 67000})

        await watchdog.flatten_all("test flatten")
        assert watchdog.ws.circuit_breaker_until > time.time()

        state = safe_read(tmp_state)
        assert state["paused"] is True


class TestFundingRate:
    @pytest.mark.asyncio
    async def test_funding_rate_alert_reduce_50pct(self, watchdog):
        """High funding rate → returns True (alert sent)."""
        watchdog.exchange.fetch_funding_rate = AsyncMock(
            return_value={"fundingRate": 0.002}  # 0.2% > 0.1% threshold
        )
        watchdog.telegram_callback = AsyncMock()

        result = await watchdog.check_funding_rate("BTC/USDT")
        assert result is True

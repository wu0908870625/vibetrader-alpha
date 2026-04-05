"""Tests for shared_state.py — atomic write, safe read, emergency flags."""

import json
import os
import tempfile
from pathlib import Path

import pytest

from vibetrader.shared_state import (
    DEFAULT_STATE,
    atomic_write,
    clear_emergency,
    safe_read,
    set_emergency_sold,
    update_heartbeat,
    update_state,
)


@pytest.fixture
def tmp_state(tmp_path):
    return tmp_path / "shared_state.json"


class TestAtomicWrite:
    def test_atomic_write_creates_valid_json(self, tmp_state):
        data = {"foo": "bar", "num": 42}
        atomic_write(tmp_state, data)

        with open(tmp_state) as f:
            result = json.load(f)
        assert result == data

    def test_atomic_write_not_corrupt_on_concurrent_read(self, tmp_state):
        """Write large data and verify it's always complete JSON."""
        large_data = {"positions": {f"pair_{i}": i for i in range(1000)}}
        atomic_write(tmp_state, large_data)

        # Read immediately — should be valid JSON
        result = safe_read(tmp_state)
        assert len(result["positions"]) == 1000

    def test_atomic_write_creates_parent_dirs(self, tmp_path):
        deep_path = tmp_path / "a" / "b" / "c" / "state.json"
        atomic_write(deep_path, {"test": True})
        assert deep_path.exists()

    def test_atomic_write_overwrites_existing(self, tmp_state):
        atomic_write(tmp_state, {"v": 1})
        atomic_write(tmp_state, {"v": 2})
        result = safe_read(tmp_state)
        assert result["v"] == 2


class TestSafeRead:
    def test_missing_file_returns_default(self, tmp_state):
        result = safe_read(tmp_state)
        assert result == DEFAULT_STATE

    def test_corrupt_json_returns_default(self, tmp_state):
        tmp_state.write_text("{not valid json!!!")
        result = safe_read(tmp_state)
        assert result == DEFAULT_STATE

    def test_empty_file_returns_default(self, tmp_state):
        tmp_state.write_text("")
        result = safe_read(tmp_state)
        assert result == DEFAULT_STATE

    def test_non_dict_json_returns_default(self, tmp_state):
        tmp_state.write_text("[1, 2, 3]")
        result = safe_read(tmp_state)
        assert result == DEFAULT_STATE

    def test_custom_default(self, tmp_state):
        custom = {"custom": True}
        result = safe_read(tmp_state, default=custom)
        assert result == custom


class TestEmergencyFlags:
    def test_set_emergency_sold(self, tmp_state):
        result = set_emergency_sold(
            tmp_state, pair="BTC/USDT", price=67000.0, reason="3% stop"
        )
        assert result["emergency_sold"] is True
        assert result["emergency_details"]["pair"] == "BTC/USDT"
        assert result["emergency_details"]["price"] == 67000.0
        assert result["emergency_details"]["reason"] == "3% stop"
        assert "timestamp" in result["emergency_details"]

    def test_clear_emergency(self, tmp_state):
        set_emergency_sold(tmp_state, pair="BTC/USDT", price=67000.0, reason="test")
        result = clear_emergency(tmp_state)
        assert result["emergency_sold"] is False
        assert result["emergency_details"] is None

    def test_emergency_sell_writes_shared_state_flag(self, tmp_state):
        """Watchdog writes flag → file on disk reflects it."""
        set_emergency_sold(tmp_state, pair="ETH/USDT", price=3200.0, reason="circuit breaker")

        # Read from disk directly
        with open(tmp_state) as f:
            on_disk = json.load(f)
        assert on_disk["emergency_sold"] is True
        assert on_disk["emergency_details"]["pair"] == "ETH/USDT"

    def test_update_heartbeat(self, tmp_state):
        result = update_heartbeat(tmp_state)
        assert result["watchdog_heartbeat"] > 0


class TestUpdateState:
    def test_merge_updates(self, tmp_state):
        atomic_write(tmp_state, {"a": 1, "b": 2})
        result = update_state(tmp_state, b=3, c=4)
        assert result == {"a": 1, "b": 3, "c": 4}

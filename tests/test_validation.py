"""Tests for validate_response.py — 10 test cases from eng review test plan."""

import pytest

from vibetrader.validate_response import validate_claude_response, ValidationResult


def _make_response(**overrides) -> dict:
    """Helper: valid BUY response with optional overrides."""
    base = {
        "action": "BUY",
        "pair": "BTC/USDT",
        "size_pct": 5.0,
        "entry_price": 68580,
        "stop_loss": 67200,  # ~2% distance
        "take_profit": 70500,
        "reasoning": "RSI 回升至 62 且 MACD 金叉",
        "confidence": 0.72,
    }
    base.update(overrides)
    return base


class TestValidResponses:
    def test_valid_buy_response(self):
        result = validate_claude_response(_make_response())
        assert result.valid is True
        assert result.parsed["action"] == "BUY"
        assert result.reject_reason is None

    def test_valid_sell_response(self):
        result = validate_claude_response(_make_response(
            action="SELL",
            stop_loss=69600,  # ~1.5% above entry
        ))
        assert result.valid is True
        assert result.parsed["action"] == "SELL"

    def test_valid_hold_response(self):
        result = validate_claude_response(_make_response(action="HOLD"))
        assert result.valid is True
        assert result.parsed["action"] == "HOLD"


class TestRejections:
    def test_missing_required_field_rejected(self):
        incomplete = _make_response()
        del incomplete["confidence"]
        result = validate_claude_response(incomplete)
        assert result.valid is False
        assert "missing field" in result.reject_reason

    def test_size_pct_exceeds_10_rejected(self):
        """size_pct > 10 must be rejected, NOT truncated."""
        result = validate_claude_response(_make_response(size_pct=15.0))
        assert result.valid is False
        assert "size_pct" in result.reject_reason

    def test_size_pct_zero_rejected(self):
        result = validate_claude_response(_make_response(size_pct=0))
        assert result.valid is False

    def test_stop_loss_too_close_rejected(self):
        """Stop loss < 0.5% from entry → rejected."""
        result = validate_claude_response(_make_response(
            entry_price=68580,
            stop_loss=68500,  # ~0.12% distance
        ))
        assert result.valid is False
        assert "stop_loss distance" in result.reject_reason

    def test_stop_loss_too_far_rejected(self):
        """Stop loss > 5% from entry → rejected."""
        result = validate_claude_response(_make_response(
            entry_price=68580,
            stop_loss=64000,  # ~6.7% distance
        ))
        assert result.valid is False
        assert "stop_loss distance" in result.reject_reason

    def test_invalid_action_rejected(self):
        result = validate_claude_response(_make_response(action="YOLO"))
        assert result.valid is False
        assert "invalid action" in result.reject_reason

    def test_confidence_out_of_range_rejected(self):
        result = validate_claude_response(_make_response(confidence=-0.1))
        assert result.valid is False
        assert "confidence" in result.reject_reason

    def test_confidence_above_1_rejected(self):
        result = validate_claude_response(_make_response(confidence=1.5))
        assert result.valid is False


class TestConfidenceAutoHold:
    def test_confidence_below_05_becomes_hold(self):
        """Low confidence auto-converts BUY → HOLD."""
        result = validate_claude_response(_make_response(confidence=0.3))
        assert result.valid is True
        assert result.parsed["action"] == "HOLD"
        assert result.parsed["_original_action"] == "BUY"
        assert result.parsed["_hold_reason"] == "confidence below 0.5"

    def test_hold_with_low_confidence_stays_hold(self):
        """HOLD with low confidence doesn't double-convert."""
        result = validate_claude_response(_make_response(action="HOLD", confidence=0.2))
        assert result.valid is True
        assert result.parsed["action"] == "HOLD"
        assert "_original_action" not in result.parsed

"""
Claude response validation.
Strict mode: reject entire decision if any field is invalid (no truncation).
"""

from dataclasses import dataclass

REQUIRED_FIELDS = [
    "action", "pair", "size_pct", "entry_price",
    "stop_loss", "take_profit", "reasoning", "confidence",
]
VALID_ACTIONS = {"BUY", "SELL", "HOLD"}


@dataclass
class ValidationResult:
    valid: bool
    parsed: dict | None
    reject_reason: str | None


def validate_claude_response(raw: dict) -> ValidationResult:
    """
    Validate a parsed Claude decision dict.
    Returns ValidationResult with valid=True/False and reject_reason if invalid.
    Low confidence (<0.5) auto-converts to HOLD (still valid).
    """
    # Check required fields
    for field in REQUIRED_FIELDS:
        if field not in raw:
            return ValidationResult(
                valid=False,
                parsed=raw,
                reject_reason=f"missing field: {field}",
            )

    # action must be BUY | SELL | HOLD
    action = raw["action"]
    if action not in VALID_ACTIONS:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"invalid action: {action}",
        )

    # size_pct: 0 < x <= 10
    size_pct = raw["size_pct"]
    if not isinstance(size_pct, (int, float)) or size_pct <= 0 or size_pct > 10:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"size_pct out of range: {size_pct} (must be 0 < x <= 10)",
        )

    # confidence: 0 <= x <= 1
    confidence = raw["confidence"]
    if not isinstance(confidence, (int, float)) or confidence < 0 or confidence > 1:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"confidence out of range: {confidence} (must be 0-1)",
        )

    # stop_loss distance from entry_price: 0.5% <= distance <= 5%
    entry_price = raw["entry_price"]
    stop_loss = raw["stop_loss"]
    if not isinstance(entry_price, (int, float)) or entry_price <= 0:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"invalid entry_price: {entry_price}",
        )
    if not isinstance(stop_loss, (int, float)) or stop_loss <= 0:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"invalid stop_loss: {stop_loss}",
        )

    distance_pct = abs(entry_price - stop_loss) / entry_price * 100
    if distance_pct < 0.5 or distance_pct > 5.0:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"stop_loss distance {distance_pct:.2f}% out of range (must be 0.5-5%)",
        )

    # take_profit sanity check
    take_profit = raw["take_profit"]
    if not isinstance(take_profit, (int, float)) or take_profit <= 0:
        return ValidationResult(
            valid=False,
            parsed=raw,
            reject_reason=f"invalid take_profit: {take_profit}",
        )

    # Low confidence auto-converts to HOLD
    result = dict(raw)
    if confidence < 0.5 and action != "HOLD":
        result["action"] = "HOLD"
        result["_original_action"] = action
        result["_hold_reason"] = "confidence below 0.5"

    return ValidationResult(valid=True, parsed=result, reject_reason=None)

"""
Claude Strategy Bridge — Freqtrade IStrategy subclass.
AI thinks (Claude API), code executes (Freqtrade).

Cycle: populate_indicators → populate_entry_trend → populate_exit_trend
On each cycle: compress market data → call Claude → validate → execute/reject → log
"""

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import anthropic
import pandas as pd
from freqtrade.strategy import IStrategy, merge_informative_pair
from pandas import DataFrame

from vibetrader.decision_log import log_decision
from vibetrader.shared_state import (
    clear_emergency,
    safe_read,
    update_state,
    STATE_PATH,
)
from vibetrader.validate_response import validate_claude_response

logger = logging.getLogger("claude_strategy")


class ClaudeStrategy(IStrategy):
    """
    Freqtrade strategy that delegates decisions to Claude.
    Hard-coded safety: all risk controls are in watchdog, not here.
    """

    INTERFACE_VERSION = 3

    # Freqtrade settings
    timeframe = "1h"
    can_short = True
    stoploss = -0.05  # Fallback only — watchdog handles real stops
    use_exit_signal = True

    # Custom settings
    claude_model = "claude-sonnet-4-20250514"
    claude_max_tokens = 512
    config_version = "v001"
    strategy_config_path = Path("config/strategy_configs/v001.json")
    state_path = STATE_PATH

    # Rate limiting: don't call Claude more than once per timeframe
    _last_claude_call: dict[str, float] = {}
    _min_call_interval_s = 3500  # ~58 min for 1H timeframe

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.client = anthropic.Anthropic()
        self._load_strategy_config()

    def _load_strategy_config(self):
        """Load the versioned strategy config (prompt template, parameters)."""
        if self.strategy_config_path.exists():
            with open(self.strategy_config_path) as f:
                self.strategy_config = json.load(f)
        else:
            self.strategy_config = {
                "system_prompt": "你是一個加密貨幣交易策略分析師。根據技術指標給出交易建議。",
                "pairs": ["BTC/USDT", "ETH/USDT", "SOL/USDT"],
                "indicators": ["rsi_14", "macd", "ema_20", "ema_50", "volume_sma_20"],
            }

    def _check_emergency(self) -> bool:
        """Check if watchdog flagged an emergency sell. Sync if needed."""
        state = safe_read(self.state_path)
        if state.get("emergency_sold"):
            details = state.get("emergency_details", {})
            logger.warning(
                f"Emergency sell detected: {details.get('pair')} @ {details.get('price')}"
            )
            # Clear the flag after acknowledging
            clear_emergency(self.state_path)
            return True
        return False

    def _is_paused(self) -> bool:
        state = safe_read(self.state_path)
        return state.get("paused", False)

    def _compress_candles(self, df: DataFrame, pair: str, n: int = 100) -> dict:
        """
        Compress last N candles + indicators into a compact dict.
        Target: ~450 tokens for 100 1H candles.
        """
        recent = df.tail(n).copy()
        indicators = self.strategy_config.get(
            "indicators", ["rsi_14", "macd", "ema_20", "ema_50"]
        )

        summary = {
            "pair": pair,
            "timeframe": self.timeframe,
            "candle_count": len(recent),
            "last_close": float(recent["close"].iloc[-1]),
            "last_volume": float(recent["volume"].iloc[-1]),
            "high_24h": float(recent["high"].tail(24).max()),
            "low_24h": float(recent["low"].tail(24).min()),
            "change_24h_pct": round(
                (float(recent["close"].iloc[-1]) - float(recent["close"].iloc[-25]))
                / float(recent["close"].iloc[-25])
                * 100,
                2,
            )
            if len(recent) > 24
            else 0,
        }

        # Add latest indicator values
        for ind in indicators:
            if ind in recent.columns:
                val = recent[ind].iloc[-1]
                if pd.notna(val):
                    summary[ind] = round(float(val), 4)

        # Trend summary (not raw candles)
        closes = recent["close"].tolist()
        if len(closes) >= 20:
            ema20 = recent["close"].ewm(span=20).mean().iloc[-1]
            ema50 = (
                recent["close"].ewm(span=50).mean().iloc[-1]
                if len(closes) >= 50
                else None
            )
            summary["trend"] = (
                "up" if float(closes[-1]) > float(ema20) else "down"
            )
            if ema50 is not None:
                summary["ema_cross"] = "golden" if float(ema20) > float(ema50) else "death"

        return summary

    def _call_claude(self, market_data: dict, pair: str) -> dict | None:
        """
        Call Claude API with compressed market data.
        Returns parsed JSON response or None on failure.
        """
        # Rate limiting
        now = time.time()
        last_call = self._last_claude_call.get(pair, 0)
        if now - last_call < self._min_call_interval_s:
            logger.debug(f"Skipping Claude call for {pair} (rate limited)")
            return None

        system_prompt = self.strategy_config.get(
            "system_prompt",
            "你是一個加密貨幣交易策略分析師。",
        )

        user_prompt = f"""分析以下市場數據並給出交易決策。

市場數據:
{json.dumps(market_data, ensure_ascii=False, indent=2)}

請用以下 JSON 格式回覆（只回覆 JSON，不要其他文字）:
{{
  "action": "BUY | SELL | HOLD",
  "pair": "{pair}",
  "size_pct": 1-10,
  "entry_price": 目前價格,
  "stop_loss": 停損價,
  "take_profit": 停利價,
  "reasoning": "分析理由（繁體中文）",
  "confidence": 0.0-1.0
}}"""

        try:
            response = self.client.messages.create(
                model=self.claude_model,
                max_tokens=self.claude_max_tokens,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
            )
            raw_text = response.content[0].text
            self._last_claude_call[pair] = now

            # Parse JSON from response
            parsed = json.loads(raw_text)
            return parsed

        except json.JSONDecodeError:
            logger.error(f"Claude returned non-JSON: {raw_text[:200]}")
            log_decision(
                pair=pair,
                cycle=self.timeframe,
                input_tokens=0,
                input_summary=market_data,
                raw_response=raw_text[:500] if 'raw_text' in dir() else "",
                parsed=None,
                validation="rejected",
                reject_reason="non-JSON response",
                config_version=self.config_version,
            )
            return None

        except Exception as e:
            logger.error(f"Claude API error: {e}")
            return None

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Add technical indicators to the dataframe."""
        # RSI
        delta = dataframe["close"].diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = gain.rolling(window=14).mean()
        avg_loss = loss.rolling(window=14).mean()
        rs = avg_gain / avg_loss
        dataframe["rsi_14"] = 100 - (100 / (1 + rs))

        # MACD
        ema12 = dataframe["close"].ewm(span=12).mean()
        ema26 = dataframe["close"].ewm(span=26).mean()
        dataframe["macd"] = ema12 - ema26
        dataframe["macd_signal"] = dataframe["macd"].ewm(span=9).mean()

        # EMAs
        dataframe["ema_20"] = dataframe["close"].ewm(span=20).mean()
        dataframe["ema_50"] = dataframe["close"].ewm(span=50).mean()

        # Volume SMA
        dataframe["volume_sma_20"] = dataframe["volume"].rolling(window=20).mean()

        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Claude decides entries."""
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0

        pair = metadata["pair"]

        # Skip if paused or emergency
        if self._is_paused() or self._check_emergency():
            return dataframe

        # Compress and call Claude
        market_data = self._compress_candles(dataframe, pair)
        raw_response = self._call_claude(market_data, pair)

        if raw_response is None:
            return dataframe

        # Validate
        result = validate_claude_response(raw_response)

        log_decision(
            pair=pair,
            cycle=self.timeframe,
            input_tokens=len(json.dumps(market_data)) // 4,  # rough estimate
            input_summary=market_data,
            raw_response=json.dumps(raw_response, ensure_ascii=False),
            parsed=result.parsed,
            validation="accepted" if result.valid else "rejected",
            reject_reason=result.reject_reason,
            config_version=self.config_version,
        )

        if not result.valid:
            logger.warning(f"Claude response rejected: {result.reject_reason}")
            return dataframe

        action = result.parsed["action"]

        # Update shared_state with position info
        if action == "BUY":
            dataframe.iloc[-1, dataframe.columns.get_loc("enter_long")] = 1
            update_state(
                self.state_path,
                positions={
                    **safe_read(self.state_path).get("positions", {}),
                    pair: {
                        "side": "long",
                        "entry_price": result.parsed["entry_price"],
                        "size_pct": result.parsed["size_pct"],
                        "confidence": result.parsed["confidence"],
                        "timestamp": time.time(),
                    },
                },
            )

        elif action == "SELL":
            dataframe.iloc[-1, dataframe.columns.get_loc("enter_short")] = 1
            update_state(
                self.state_path,
                positions={
                    **safe_read(self.state_path).get("positions", {}),
                    pair: {
                        "side": "short",
                        "entry_price": result.parsed["entry_price"],
                        "size_pct": result.parsed["size_pct"],
                        "confidence": result.parsed["confidence"],
                        "timestamp": time.time(),
                    },
                },
            )

        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Exit signals — watchdog handles emergency exits, this handles normal exits."""
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0

        # Emergency exit is handled by watchdog + shared_state flag
        # Normal take-profit/stop-loss handled by Freqtrade's built-in mechanisms
        return dataframe

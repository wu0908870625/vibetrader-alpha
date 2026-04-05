"""
Decision log writer — JSONL format with monthly rotation.
File path: data/decision_log_YYYY-MM.jsonl
Consumers: Streamlit dashboard, self-evolution loop, backtest comparison.
"""

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_DIR = Path("data")


def _current_log_path() -> Path:
    """Return path for current month's log file."""
    now = datetime.now(timezone.utc)
    return DATA_DIR / f"decision_log_{now.strftime('%Y-%m')}.jsonl"


def log_decision(
    pair: str,
    cycle: str,
    input_tokens: int,
    input_summary: dict,
    raw_response: str,
    parsed: dict | None,
    validation: str,
    reject_reason: str | None = None,
    execution: dict | None = None,
    config_version: str = "v001",
    market_state: str = "unknown",
    path: Path | None = None,
) -> dict:
    """
    Append one decision record to the JSONL log.
    Returns the record dict.
    """
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "pair": pair,
        "cycle": cycle,
        "input_tokens": input_tokens,
        "input_summary": input_summary,
        "raw_response": raw_response,
        "parsed": parsed,
        "validation": validation,
        "reject_reason": reject_reason,
        "execution": execution,
        "config_version": config_version,
        "market_state": market_state,
    }

    log_path = path or _current_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with open(log_path, "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    return record


def read_log(path: Path | None = None) -> list[dict]:
    """Read all records from a log file. Defaults to current month."""
    log_path = path or _current_log_path()
    if not log_path.exists():
        return []

    records = []
    with open(log_path, "r") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


def list_log_files() -> list[Path]:
    """List all decision log files sorted by date (newest first)."""
    if not DATA_DIR.exists():
        return []
    files = sorted(DATA_DIR.glob("decision_log_*.jsonl"), reverse=True)
    return files


def get_stats(path: Path | None = None) -> dict[str, Any]:
    """Quick stats for dashboard: total decisions, accept/reject counts, win rate stub."""
    records = read_log(path)
    total = len(records)
    accepted = sum(1 for r in records if r.get("validation") == "accepted")
    rejected = total - accepted

    actions = {}
    for r in records:
        if r.get("parsed") and r.get("validation") == "accepted":
            action = r["parsed"].get("action", "UNKNOWN")
            actions[action] = actions.get(action, 0) + 1

    return {
        "total": total,
        "accepted": accepted,
        "rejected": rejected,
        "actions": actions,
    }

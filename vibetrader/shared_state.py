"""
Atomic read/write for shared_state.json.
Watchdog and Freqtrade both access this file — atomic writes prevent corruption.
"""

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_STATE = {
    "positions": {},
    "emergency_sold": False,
    "emergency_details": None,
    "watchdog_heartbeat": 0,
    "paused": False,
}

STATE_PATH = Path("data/shared_state.json")


def atomic_write(path: Path, data: dict) -> None:
    """Write JSON to path via temp file + os.rename (atomic on POSIX)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=".shared_state_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp_path, str(path))
    except BaseException:
        # Clean up temp file on any failure
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def safe_read(path: Path = STATE_PATH, default: dict | None = None) -> dict:
    """Read JSON from path. Returns default on missing file or corrupt JSON."""
    if default is None:
        default = dict(DEFAULT_STATE)

    path = Path(path)
    if not path.exists():
        return default

    try:
        with open(path, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default
        return data
    except (json.JSONDecodeError, OSError):
        return default


def update_state(path: Path = STATE_PATH, **updates: Any) -> dict:
    """Read current state, merge updates, write back atomically."""
    state = safe_read(path)
    state.update(updates)
    atomic_write(path, state)
    return state


def set_emergency_sold(
    path: Path = STATE_PATH,
    pair: str = "",
    price: float = 0.0,
    reason: str = "",
) -> dict:
    """Watchdog calls this after ccxt emergency sell."""
    return update_state(
        path,
        emergency_sold=True,
        emergency_details={
            "pair": pair,
            "price": price,
            "reason": reason,
            "timestamp": time.time(),
        },
    )


def clear_emergency(path: Path = STATE_PATH) -> dict:
    """ClaudeStrategy calls this after syncing Freqtrade ledger."""
    return update_state(
        path,
        emergency_sold=False,
        emergency_details=None,
    )


def update_heartbeat(path: Path = STATE_PATH) -> dict:
    """Watchdog writes heartbeat timestamp each cycle."""
    return update_state(path, watchdog_heartbeat=time.time())

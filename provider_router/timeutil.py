from __future__ import annotations

import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any



DEFAULT_LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
DEFAULT_TEAMMATES_DB = DEFAULT_LOCALAPPDATA / "hermes" / "plugin-data" / "hermes-teammates" / "data.db"


def resolve_data_dir(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    override = os.environ.get("PROVIDER_ROUTER_DATA_DIR")
    return Path(override) if override else DEFAULT_LOCALAPPDATA / "ProviderRouter"


DEFAULT_DATA_DIR = resolve_data_dir()
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "usage-watch.sqlite3"
DEFAULT_HISTORY_DB = DEFAULT_DATA_DIR / "history.sqlite3"
DEFAULT_FREEPOOL_DIR = DEFAULT_DATA_DIR / "FreePool"
DEFAULT_CODEX_DIR = Path.home() / ".codex" / "sessions"


DEFAULT_LOCAL_HOSTS_CONFIG = Path(
    os.environ.get("PROVIDER_ROUTER_LOCAL_HOSTS_CONFIG", str(DEFAULT_DATA_DIR / "local-hosts.json"))
)

# Standard billing-equivalent weights (1.0x uncached in, 0.10x cache read, 1.25x cache write, 6.0x out)
EQ_W_IN = 1.0
EQ_W_CACHE_READ = 0.10
EQ_W_CACHE_WRITE = 1.25
EQ_W_OUT = 6.0
WEEKS_PER_MONTH = 30.4375 / 7.0  # ~4.3482 weeks/month for subdividing monthly pools to weekly


def weighted_equiv_tokens(inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> float:
    return (
        EQ_W_IN * max(0, int(inp or 0))
        + EQ_W_CACHE_READ * max(0, int(cache_read or 0))
        + EQ_W_CACHE_WRITE * max(0, int(cache_write or 0))
        + EQ_W_OUT * max(0, int(out or 0))
    )


WINDOW_ORDER = {"5h": 1, "daily": 2, "weekly": 3, "monthly": 4}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc)
        except (OSError, ValueError, OverflowError):
            return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def norm_window(label: str | None) -> str:
    s = (label or "").strip().lower()
    if re.match(r"^(session|5h|5-hour|five hour)", s):
        return "5h"
    if re.match(r"^(daily|1d|24h)", s):
        return "daily"
    if re.match(r"^(weekly|7d|week)", s):
        return "weekly"
    if re.match(r"^(monthly|month)", s):
        return "monthly"
    return s or "window"


def model_family(model: str | None, pool: str) -> str:
    m = (model or "").strip().lower()
    if not m:
        return "pool-avg"
    if "opus" in m:
        return "claude-opus-5-5"
    if "sonnet" in m:
        return "claude-sonnet-5-5"
    if "fable" in m:
        return "claude-fable-5-2"
    if "neon" in m:
        return "gemini-4-neon"
    if "carbon" in m:
        return "gemini-4-carbon"
    if "helium" in m:
        return "gemini-helium"
    if "hydrogen" in m:
        return "gemini-4-hydrogen"
    if "astra" in m:
        return "gpt-6.3-astra"
    if "luna" in m:
        return "gpt-6-luna"
    return m


def parse_retry_after(reason: str | None, now: datetime) -> datetime | None:
    if not reason:
        return None
    m_dt = re.search(r"\((\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", reason)
    if m_dt:
        try:
            local_tz = datetime.now().astimezone().tzinfo
            dt = datetime.strptime(m_dt.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=local_tz)
            dt_utc = dt.astimezone(timezone.utc)
            if dt_utc > now:
                return dt_utc + timedelta(seconds=30)
        except ValueError:
            pass
    mins = 0
    mh = re.search(r"(\d+)\s*h", reason)
    mm = re.search(r"(\d+)\s*m", reason)
    ms = re.search(r"(\d+)\s*s", reason)
    if mh:
        mins += int(mh.group(1)) * 60
    if mm:
        mins += int(mm.group(1))
    if mins > 0:
        return now + timedelta(minutes=mins, seconds=30)
    if ms:
        return now + timedelta(seconds=int(ms.group(1)) + 15)
    return now + timedelta(minutes=15)


def _percentile(vals: list[float], p: float) -> int | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return int(round(s[idx]))


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default

"""KR market breadth: the share of screening-universe stocks closing above their 200-session average.

tools/run_market_breadth.py computes one value per completed session and stores it in
``runtime/market_breadth_kr.json``; the narrow-bull buy gate (prism_core.deceptive_bull) reads the
value of exactly the previous session. A missing or incomplete day stays unknown (None), never an
older day's value.
"""
import json
import os
import tempfile
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "runtime" / "market_breadth_kr.json"
MA_SESSIONS = 200
MIN_SESSIONS = 150     # a shorter history has no average: the stock leaves the denominator
MIN_COVERAGE = 0.9     # below this share of the universe answering, the day is not written
KEEP_DAYS = 400


def above_average(closes):
    """Is the last close above its 200-session simple average? None with fewer than 150 closes."""
    if len(closes) < MIN_SESSIONS:
        return None
    window = closes[-MA_SESSIONS:]
    return closes[-1] > sum(window) / len(window)


def summarize(flags, universe_size):
    """{share, above, total} from the answered stocks' above_average flags; None when too few answered."""
    total = sum(flag is not None for flag in flags)
    if not universe_size or len(flags) < MIN_COVERAGE * universe_size or not total:
        return None
    above = sum(flag is True for flag in flags)
    return {"share": round(above / total, 4), "above": above, "total": total}


def load(path=None):
    try:
        return json.loads(Path(path or PATH).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def breadth_on(day, path=None):
    """The share recorded for exactly ``day`` (a date); None when that day has no value."""
    entry = load(path).get(day.isoformat()) if day is not None else None
    share = entry.get("share") if isinstance(entry, dict) else None
    return float(share) if isinstance(share, (int, float)) and not isinstance(share, bool) else None


def save(entries, path=None):
    """Merge ``{YYYY-MM-DD: entry}`` into the file atomically and keep the newest KEEP_DAYS days.

    A backfilled entry (today's universe applied to a past session) never replaces a value
    computed for that session at the time.
    """
    path = Path(path or PATH)
    data = load(path)
    for day, entry in entries.items():
        if not (entry.get("backfill") and day in data and not data[day].get("backfill")):
            data[day] = entry
    data = {day: data[day] for day in sorted(data)[-KEEP_DAYS:]}
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
        temporary = Path(handle.name)
        json.dump(data, handle, allow_nan=False, indent=1)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return data

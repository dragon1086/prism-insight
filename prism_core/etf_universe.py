"""Local ETF/ETN database for the Telegram /etf assistant (information only, never a trading input).

Sources (no unlicensed scraping):
- KR: the KIS stock master lists every ETF/ETN; KIS quotes give NAV, premium, tracking error,
  net assets, multiple, manager and index, and the component API gives about the top 30 holdings.
- US: the KIS overseas masters list every ETP with its previous close; the KIS product master
  gives the tracking multiple and listed shares; holdings and net assets come from the fund's
  latest SEC N-PORT filing (quarterly, published about 60 days after the period), refreshed a
  few hundred funds per run.

Each sync builds the whole market in memory and swaps it in one transaction, so the bot always
reads a complete snapshot. A value the source does not give stays NULL (unknown), never 0.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import sqlite3
import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

DB_ENV = "PRISM_ETF_DB_PATH"
DEFAULT_DB = Path(__file__).resolve().parents[1] / "runtime" / "etf_universe.sqlite"
_US_MASTERS = ("nas", "nys", "ams")
_US_MASTER_URL = "https://new.real.download.dws.co.kr/common/master/{m}mst.cod.zip"
_US_KIND = {"001": "ETF", "002": "ETN", "003": "ETC", "004": "기타 ETP", "005": "VIX ETF", "006": "VIX ETN"}
_SEC_RECHECK_DAYS = 30

# KR tracked-index name -> a US ETF on the same index that files N-PORT (unit trusts such as SPY, QQQ
# and DIA file none). Only well-known pairs; a KR product's real holdings can still differ (hedging,
# replication, cash), so answers label these as reference only.
_INDEX_PROXIES = (
    (re.compile(r"^sp500(index)?(tr|pr|totalreturn|pricereturn)?h?$"), "IVV"),
    (re.compile(r"^nasdaq100(index)?(tr|pr|totalreturn|pricereturn)?h?$"), "QQQM"),
    (re.compile(r"^phlxsemiconductor(sector)?(index)?(tr|pr|totalreturn|pricereturn)?h?$"), "SOXQ"),
    (re.compile(r"^dowjonesusdividend100(index)?(pricereturn|totalreturn)?(index)?h?$"), "SCHD"),
    (re.compile(r"^russell2000(index)?(tr|pr)?h?$"), "IWM"),
)
PROXY_TICKERS = frozenset(ticker for _, ticker in _INDEX_PROXIES)


def index_proxy(index_name: str | None) -> str | None:
    key = re.sub(r"[^a-z0-9]", "", (index_name or "").lower())
    return next((ticker for pattern, ticker in _INDEX_PROXIES if pattern.match(key)), None)

SCHEMA = """
CREATE TABLE IF NOT EXISTS etf (
    market TEXT NOT NULL,              -- 'KR' or 'US'
    code TEXT NOT NULL,                -- KR short code (069500, 0192L0, Q500067) or US ticker
    name TEXT,                         -- KR Korean name / US KIS display name
    name_en TEXT,                      -- US English name
    exchange TEXT,                     -- KOSPI / NASD / NYSE / AMEX
    kind TEXT,                         -- ETF, ETN, ETC, VIX ETF ...
    category TEXT,                     -- KR fund type (수익증권형 ...)
    manager TEXT,                      -- KR asset manager or ETN issuer
    index_name TEXT,                   -- KR tracked index
    multiple REAL,                     -- daily tracking multiple (2 = 2x, -1 = inverse); NULL unknown
    currency TEXT,                     -- KRW / USD
    price REAL,                        -- KR last quote at sync / US previous close
    day_change_pct REAL,               -- KR only
    volume REAL,                       -- KR only
    nav REAL,                          -- KR only
    premium_pct REAL,                  -- KR: (price - NAV) / NAV %
    tracking_error_pct REAL,           -- KR only
    net_assets REAL,                   -- in `currency`
    net_assets_basis TEXT,             -- how net_assets was obtained
    listed_shares REAL,
    listed_date TEXT,                  -- YYYYMMDD, KR only
    maturity TEXT,                     -- ETN maturity YYYYMMDD
    component_count INTEGER,           -- KR: KIS count, US: N-PORT positions
    from_year_high_pct REAL,           -- KR only: price vs this year's high, %
    facts_as_of TEXT,                  -- sync time (KST ISO) for the row
    holdings_as_of TEXT,               -- KR: sync date, US: N-PORT report period
    holdings_source TEXT,              -- 'KIS top ~30' / 'SEC N-PORT'
    sec_checked_at TEXT,               -- US: last N-PORT lookup attempt
    PRIMARY KEY (market, code)
);
CREATE TABLE IF NOT EXISTS holding (
    market TEXT NOT NULL,
    etf_code TEXT NOT NULL,
    rank INTEGER NOT NULL,
    name TEXT,                         -- holding name as the source gives it
    code TEXT,                         -- KR stock code; US: CUSIP when given
    weight_pct REAL,                   -- % of the fund (negative for short swaps)
    PRIMARY KEY (market, etf_code, rank)
);
CREATE INDEX IF NOT EXISTS holding_name ON holding(name);
CREATE INDEX IF NOT EXISTS holding_code ON holding(code);
CREATE TABLE IF NOT EXISTS sync_log (
    market TEXT, started_at TEXT, finished_at TEXT, total INTEGER, ok INTEGER, failed INTEGER, note TEXT
);
"""

ETF_COLUMNS = ("market", "code", "name", "name_en", "exchange", "kind", "category", "manager", "index_name",
               "multiple", "currency", "price", "day_change_pct", "volume", "nav", "premium_pct",
               "tracking_error_pct", "net_assets", "net_assets_basis", "listed_shares", "listed_date", "maturity",
               "component_count", "from_year_high_pct", "facts_as_of", "holdings_as_of", "holdings_source",
               "sec_checked_at")


_INSERT_ETF = (
    "INSERT INTO etf ("
    "market, code, name, name_en, exchange, kind, category, manager, index_name, "
    "multiple, currency, price, day_change_pct, volume, nav, premium_pct, "
    "tracking_error_pct, net_assets, net_assets_basis, listed_shares, listed_date, "
    "maturity, component_count, from_year_high_pct, facts_as_of, holdings_as_of, "
    "holdings_source, sec_checked_at"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def db_path() -> Path:
    return Path(os.environ.get(DB_ENV) or DEFAULT_DB)


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=9))).replace(tzinfo=None).isoformat(timespec="minutes")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def replace_market(conn: sqlite3.Connection, market: str, rows: list[dict], holdings: dict[str, list[dict]],
                   *, started_at: str, failed: int, note: str = "") -> None:
    """Swap one market's rows and holdings in a single transaction."""
    with conn:
        conn.execute("DELETE FROM etf WHERE market = ?", (market,))
        conn.execute("DELETE FROM holding WHERE market = ?", (market,))
        conn.executemany(_INSERT_ETF,
                         [tuple(row.get(c) for c in ETF_COLUMNS) for row in rows])
        conn.executemany("INSERT INTO holding (market, etf_code, rank, name, code, weight_pct) VALUES (?,?,?,?,?,?)",
                         [(market, code, rank, h.get("name"), h.get("code"), h.get("weight"))
                          for code, items in holdings.items() for rank, h in enumerate(items, 1)])
        conn.execute("INSERT INTO sync_log VALUES (?,?,?,?,?,?,?)",
                     (market, started_at, _now(), len(rows) + failed, len(rows), failed, note))


def _previous(conn: sqlite3.Connection, market: str) -> tuple[dict, dict]:
    conn.row_factory = sqlite3.Row
    rows = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM etf WHERE market = ?", (market,))}
    held: dict[str, list[dict]] = {}
    for r in conn.execute("SELECT etf_code, name, code, weight_pct FROM holding WHERE market = ? ORDER BY etf_code, rank",
                          (market,)):
        held.setdefault(r["etf_code"], []).append({"name": r["name"], "code": r["code"], "weight": r["weight_pct"]})
    conn.row_factory = None
    return rows, held


def sync_kr(conn: sqlite3.Connection, *, source=None, pause: float = 0.2, limit: int | None = None,
            min_ok_ratio: float = 0.7) -> dict:
    """Refresh every KR ETF/ETN from KIS (two quote calls each, paced to share the key with trading)."""
    from cores.kis_market_snapshot import fetch_kis_master_etps
    from prism_core.etf_report import kr_etf_facts

    started = _now()
    universe = sorted(fetch_kis_master_etps().items())[:limit]
    rows, holdings, failed = [], {}, 0
    for code, name in universe:
        try:
            facts = kr_etf_facts(code, source=source)
        except Exception as e:  # noqa: BLE001 - one product failing must not stop the run
            failed += 1
            logger.warning("KR ETF %s skipped: %s", code, type(e).__name__)
            continue
        finally:
            time.sleep(pause)
        rows.append({
            "market": "KR", "code": code, "name": name, "exchange": "KRX", "kind": facts.get("kind"),
            "category": facts.get("category"), "manager": facts.get("manager"), "index_name": facts.get("index"),
            "multiple": facts.get("multiple"), "currency": "KRW", "price": facts.get("price"),
            "day_change_pct": facts.get("day_change"), "volume": facts.get("volume"), "nav": facts.get("nav"),
            "premium_pct": facts.get("premium"), "tracking_error_pct": facts.get("tracking_error"),
            "net_assets": facts.get("net_assets"), "net_assets_basis": "KIS 순자산총액" if facts.get("net_assets") else None,
            "listed_shares": facts.get("listed_shares"), "listed_date": facts.get("listed"),
            "maturity": facts.get("maturity"),
            "component_count": int(facts["component_count"]) if facts.get("component_count") else None,
            "from_year_high_pct": facts.get("from_year_high"), "facts_as_of": started,
            "holdings_as_of": started[:10] if facts.get("holding_rows") else None,
            "holdings_source": "KIS 상위 약 30개" if facts.get("holding_rows") else None,
        })
        holdings[code] = facts.get("holding_rows") or []
    if not universe or len(rows) < len(universe) * min_ok_ratio:
        raise RuntimeError(f"KR ETF sync kept the previous snapshot: {len(rows)}/{len(universe)} products fetched")
    replace_market(conn, "KR", rows, holdings, started_at=started, failed=failed)
    return {"total": len(universe), "ok": len(rows), "failed": failed}


def parse_us_master(content: bytes, exchange: str) -> list[dict]:
    """ETP rows of one KIS overseas master (tab-separated, cp949): security type 3 = ETP."""
    out = []
    for line in content.decode("cp949", errors="replace").splitlines():
        cols = line.split("\t")
        if len(cols) < 23 or cols[8].strip() != "3":
            continue
        out.append({"code": cols[4].strip(), "name": cols[6].strip() or None, "name_en": cols[7].strip() or None,
                    "exchange": exchange, "kind": _US_KIND.get(cols[22].strip(), "ETP"),
                    "price": _num(cols[12])})
    return out


def _num(value):
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _name_multiple(text: str):
    """Fallback multiple from KIS display names such as 'PROSHARES QQQ -3X' (None when not stated)."""
    match = re.search(r"(-?\d(?:\.\d+)?)\s*X\b", (text or "").upper())
    return float(match.group(1)) if match else None


def sync_us(conn: sqlite3.Connection, *, pause: float = 0.15, sec_max: int = 200, sec_pause: float = 1.0,
            limit: int | None = None, download=None, product_info=None, nport=None, series_table=None) -> dict:
    """Refresh US ETPs from KIS; roll SEC N-PORT holdings for up to ``sec_max`` funds, stopping at the
    first SEC refusal so a block is never extended."""
    import requests

    from prism_core import us_fund_holdings, us_market_data

    download = download or (lambda url: requests.get(url, timeout=30).content)
    product_info = product_info or us_market_data.product_info
    nport = nport or us_fund_holdings._from_series
    series_table = series_table or us_fund_holdings.series_table
    started = _now()
    exchange = {"nas": "NASD", "nys": "NYSE", "ams": "AMEX"}
    universe: list[dict] = []
    for market in _US_MASTERS:
        with zipfile.ZipFile(io.BytesIO(download(_US_MASTER_URL.format(m=market)))) as archive:
            universe += parse_us_master(archive.read(archive.namelist()[0]), exchange[market])
    universe = universe[:limit]
    if not universe or (limit is None and len(universe) < 3000):  # about 6,300 ETPs listed in Dec 2026
        raise RuntimeError(f"US ETP master too small ({len(universe)}); previous snapshot kept")

    previous, held = _previous(conn, "US")
    rows, failed = [], 0
    for item in universe:
        old = previous.get(item["code"], {})
        row = {**{c: old.get(c) for c in ETF_COLUMNS}, **item, "market": "US", "currency": "USD", "facts_as_of": started}
        try:
            info = product_info(item["code"])
            row["multiple"] = _num(info.get("etp_chas_erng_rt_dbnb"))
            row["listed_shares"] = _num(info.get("lstg_stck_num"))
        except Exception as e:  # noqa: BLE001 - keep the previous values, fall back to the name
            failed += 1
            logger.warning("US ETP %s product info skipped: %s", item["code"], type(e).__name__)
            if row.get("multiple") is None:
                row["multiple"] = _name_multiple(item.get("name") or "")
        finally:
            time.sleep(pause)
        if row.get("net_assets_basis") != "SEC N-PORT" and row.get("listed_shares") and row.get("price"):
            row["net_assets"] = row["listed_shares"] * row["price"]
            row["net_assets_basis"] = "상장주식수×전일 종가 추정"
        rows.append(row)

    note = _roll_nport(rows, held, sec_max=sec_max, sec_pause=sec_pause, nport=nport, series_table=series_table)
    replace_market(conn, "US", rows, {r["code"]: held.get(r["code"], []) for r in rows},
                   started_at=started, failed=failed, note=note)
    return {"total": len(universe), "ok": len(rows), "failed": failed, "sec": note}


def _roll_nport(rows, held, *, sec_max, sec_pause, nport, series_table) -> str:
    if sec_max <= 0:
        return "sec skipped"
    now = datetime.now()
    due = [r for r in rows if not r.get("sec_checked_at")
           or (now - datetime.fromisoformat(r["sec_checked_at"])).days >= _SEC_RECHECK_DAYS]
    # Same-index reference funds first, then never-checked, then largest.
    due.sort(key=lambda r: (r["code"] not in PROXY_TICKERS, r.get("sec_checked_at") is not None, -(r.get("net_assets") or 0)))
    due = due[:sec_max]
    if not due:
        return "sec nothing due"
    try:
        table = series_table()
    except Exception as e:  # noqa: BLE001 - SEC refused or unreachable: stop, keep old holdings
        return f"sec unavailable: {e}"
    from prism_core import us_fund_holdings

    done = skipped = 0
    for row in due:
        series = table.get(row["code"].upper())
        row["sec_checked_at"] = _now()
        if not series:
            continue  # not a registered fund series (e.g. a unit trust); recheck in 30 days
        time.sleep(sec_pause)
        try:
            parsed = nport(series)
        except Exception as e:  # noqa: BLE001
            if us_fund_holdings.is_refusal(e):  # SEC refused or throttled: stop so a block is never extended
                row["sec_checked_at"] = None
                return f"sec stopped after {done}: {e}"
            skipped += 1  # this filing only; a gateway error or timeout retries next run, others in 30 days
            if us_fund_holdings.is_transient(e):
                row["sec_checked_at"] = None
            logger.warning("N-PORT skipped for %s: %s", row["code"], e)
            continue
        done += 1
        if not parsed:
            continue
        held[row["code"]] = [{"name": h["name"], "code": h.get("cusip"), "weight": h["weight"]}
                             for h in parsed.get("holding_rows") or []]
        row["holdings_as_of"] = parsed.get("report_date")
        row["holdings_source"] = "SEC N-PORT"
        row["component_count"] = parsed.get("holdings_count")
        if parsed.get("net_assets"):
            row["net_assets"], row["net_assets_basis"] = parsed["net_assets"], "SEC N-PORT"
    return f"sec refreshed {done}/{len(due)}" + (f", skipped {skipped}" if skipped else "")


# ---------------------------------------------------------------- read side (bot tools)

def _ro(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    if not path.exists():
        raise FileNotFoundError("ETF database has not been built yet")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                    getattr(sqlite3, "SQLITE_RECURSIVE", 33)}


def run_readonly_sql(sql: str, *, path: Path | None = None, max_rows: int = 80, seconds: float = 3.0) -> dict:
    """One SELECT/WITH statement on a read-only connection; anything else is refused."""
    statement = (sql or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", statement) or ";" in statement:
        return {"error": "SELECT 또는 WITH로 시작하는 조회문 하나만 실행할 수 있습니다."}
    conn = _ro(path)
    deadline = time.monotonic() + seconds
    conn.set_authorizer(lambda action, *args: sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY)
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 5000)
    try:
        # Model-written SQL by design: read-only URI, authorizer (SELECT/READ/FUNCTION only), one statement, time limit.
        cursor = conn.execute(statement)  # nosec B608  # nosemgrep
        rows = cursor.fetchmany(max_rows + 1)
        columns = [d[0] for d in cursor.description or []]
    except sqlite3.Error as e:
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()
    return {"columns": columns, "rows": [list(r) for r in rows[:max_rows]], "truncated": len(rows) > max_rows}


def search(text: str, market: str = "ALL", limit: int = 20, *, path: Path | None = None) -> list[dict]:
    """Products whose code, names, index or manager contain every word of ``text`` (largest first)."""
    words = [w for w in re.split(r"\s+", (text or "").strip()) if w][:6]
    sql = ("SELECT market, code, name, name_en, kind, manager, index_name, multiple, currency, price, "
           "premium_pct, net_assets, net_assets_basis, holdings_as_of FROM etf WHERE 1=1")
    args: list = []
    if market.upper() in ("KR", "US"):
        sql += " AND market = ?"
        args.append(market.upper())
    for word in words:
        sql += (" AND (code LIKE ? OR name LIKE ? OR IFNULL(name_en,'') LIKE ? OR IFNULL(index_name,'') LIKE ?"
                " OR IFNULL(manager,'') LIKE ?)")
        args += [f"%{word}%"] * 5
    sql += " ORDER BY net_assets IS NULL, net_assets DESC LIMIT ?"
    args.append(max(1, min(int(limit), 50)))
    with closing(_ro(path)) as conn:
        # Constant SQL fragments only; every user word is a bound parameter.
        return [dict(r) for r in conn.execute(sql, args)]  # nosec B608  # nosemgrep


def profile(market: str, code: str, *, path: Path | None = None) -> dict | None:
    with closing(_ro(path)) as conn:
        row = conn.execute("SELECT * FROM etf WHERE market = ? AND UPPER(code) = UPPER(?)",
                           (market.upper(), code.strip())).fetchone()
        if not row:
            return None
        holdings = [dict(r) for r in conn.execute(
            "SELECT rank, name, code, weight_pct FROM holding WHERE market = ? AND etf_code = ? ORDER BY rank",
            (row["market"], row["code"]))]
        result = {**dict(row), "holdings": holdings}
        proxy = index_proxy(row["index_name"]) if row["market"] == "KR" and not holdings else None
        if proxy:
            ref = conn.execute("SELECT name, holdings_as_of FROM etf WHERE market = 'US' AND code = ?", (proxy,)).fetchone()
            ref_holdings = [dict(r) for r in conn.execute(
                "SELECT rank, name, weight_pct FROM holding WHERE market = 'US' AND etf_code = ? ORDER BY rank LIMIT 15",
                (proxy,))]
            if ref and ref_holdings:
                result["same_index_us_etf"] = {
                    "code": proxy, "name": ref["name"], "holdings_as_of": ref["holdings_as_of"], "holdings": ref_holdings,
                    "note": "같은 지수를 따르는 미국 ETF의 SEC 공시 구성입니다. 이 국내 상품의 실제 구성과 다를 수 있습니다."}
    return result


def holders(stock: str, market: str = "ALL", min_weight: float = 0.0, limit: int = 25,
            *, path: Path | None = None) -> list[dict]:
    """ETFs holding a stock (name or code match), heaviest weight first."""
    sql = ("SELECT h.market, h.etf_code, e.name AS etf_name, e.kind, e.multiple, h.name AS holding, h.code AS holding_code, "
           "h.weight_pct, e.net_assets, e.currency, e.holdings_as_of FROM holding h JOIN etf e "
           "ON e.market = h.market AND e.code = h.etf_code WHERE (h.name LIKE ? OR h.code = ?) AND IFNULL(h.weight_pct,0) >= ?")
    args: list = [f"%{stock.strip()}%", stock.strip(), float(min_weight)]
    if market.upper() in ("KR", "US"):
        sql += " AND h.market = ?"
        args.append(market.upper())
    sql += " ORDER BY h.weight_pct DESC LIMIT ?"
    args.append(max(1, min(int(limit), 60)))
    with closing(_ro(path)) as conn:
        # Constant SQL fragments only; the stock text and limits are bound parameters.
        return [dict(r) for r in conn.execute(sql, args)]  # nosec B608  # nosemgrep


def overlap(market_a: str, code_a: str, market_b: str, code_b: str, *, path: Path | None = None) -> dict:
    """Overlap of the known holdings of two products (sum of the smaller weight per shared holding)."""
    a, b = profile(market_a, code_a, path=path), profile(market_b, code_b, path=path)
    if not a or not b:
        return {"error": "두 상품 중 하나를 데이터에서 찾지 못했습니다."}

    def key(h):
        return (h.get("code") or h.get("name") or "").upper()

    weights_b = {key(h): h for h in b["holdings"]}
    shared = [{"holding": h["name"], "weight_a": h["weight_pct"], "weight_b": weights_b[key(h)]["weight_pct"]}
              for h in a["holdings"] if key(h) in weights_b]
    total = sum(min(s["weight_a"] or 0, s["weight_b"] or 0) for s in shared)
    return {"a": f"{a['name']} ({a['code']})", "b": f"{b['name']} ({b['code']})", "shared": shared,
            "overlap_pct_of_known": round(total, 2), "known_holdings": [len(a["holdings"]), len(b["holdings"])],
            "basis": [a.get("holdings_source"), b.get("holdings_source")]}


def status(*, path: Path | None = None) -> dict:
    try:
        with closing(_ro(path)) as conn:
            counts = {r["market"]: r["n"] for r in conn.execute("SELECT market, COUNT(*) n FROM etf GROUP BY market")}
            with_holdings = {r["market"]: r["n"] for r in conn.execute(
                "SELECT market, COUNT(DISTINCT etf_code) n FROM holding GROUP BY market")}
            last = {r["market"]: dict(r) for r in conn.execute(
                "SELECT market, MAX(finished_at) finished_at, note FROM sync_log GROUP BY market")}
    except FileNotFoundError:
        return {"error": "ETF 데이터가 아직 준비되지 않았습니다."}
    return {"products": counts, "with_holdings": with_holdings, "last_sync": last}


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)

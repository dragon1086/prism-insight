"""US ETF holdings from the fund's latest public SEC N-PORT filing (report-only facts).

Ticker -> series (company_tickers_mf.json) -> the series' latest NPORT-P (browse-edgar
atom feed) -> primary_doc.xml. N-PORT is quarterly and published about 60 days after
the period, so the report date travels with the numbers. Transport reuses the pinned,
allowlisted SEC fetch in ``us_official_company_sources``; any failure returns None and
the report prints the holdings as unknown.
"""

from __future__ import annotations

import json
import logging
import re

from lxml import etree

logger = logging.getLogger(__name__)

_TICKERS_URL = "https://www.sec.gov/files/company_tickers_mf.json"
# The atom output answers HTTP 400 for series ids (2026-12-09); the HTML list works and is newest first.
_SERIES_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={series}&type=NPORT-P&count=10"


# Rows kept per fund for reverse lookups: equal-weight theme funds hold 50-100 names (QTUM ~70).
HOLDING_ROWS = 300
# Broad-market funds list thousands of positions; their N-PORT XML runs to tens of megabytes.
_NPORT_MAX_BYTES = 80_000_000


def _get(url: str, *, max_bytes: int | None = None, timeout: float = 15) -> bytes:
    from prism_core.us_official_company_sources import MAX_BYTES, _fetch

    return _fetch(url, timeout=timeout, max_bytes=max_bytes or MAX_BYTES)[0]


def is_refusal(error: Exception) -> bool:
    """SEC refused or throttled us (stop all SEC work) rather than one filing failing."""
    return str(error) in ("http_403", "http_429")


def is_transient(error: Exception) -> bool:
    """A gateway error or timeout on one filing: worth retrying on the next run."""
    text = str(error)
    return isinstance(error, TimeoutError) or text.startswith("http_5") or "timed out" in text


def _series_for(ticker: str):
    table = json.loads(_get(_TICKERS_URL))
    fields = table.get("fields") or []
    for row in table.get("data") or []:
        item = dict(zip(fields, row))
        if str(item.get("symbol", "")).upper() == ticker:
            return int(item["cik"]), str(item["seriesId"])
    return None


def _latest_filing_dir(series: str) -> str | None:
    page = _get(_SERIES_URL.format(series=series)).decode("utf-8", "replace")
    match = re.search(r"/Archives/edgar/data/(\d+)/(\d{18})/", page)
    return f"https://www.sec.gov/Archives/edgar/data/{match.group(1)}/{match.group(2)}" if match else None


def parse_nport(xml: bytes, series: str, top: int = 10) -> dict | None:
    """Net assets, report date and the largest holdings of one N-PORT primary document."""
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))

    def text(node, name):
        found = node.xpath(f".//*[local-name()='{name}']")
        return found[0].text.strip() if found and found[0].text else None

    if text(root, "seriesId") != series:
        return None
    holdings, details = [], []
    for item in root.xpath(".//*[local-name()='invstOrSec']"):
        try:
            weight = float(text(item, "pctVal") or "")
        except ValueError:
            continue
        name = text(item, "name")
        if not name or name.upper() in ("N/A", "NA", "NONE"):  # swaps and cash lines name the position in title
            name = text(item, "title") or name
        if name:
            holdings.append((name, weight))
            details.append({"name": name, "title": text(item, "title"), "cusip": text(item, "cusip"),
                            "weight": weight})
    holdings.sort(key=lambda h: -abs(h[1]))
    details.sort(key=lambda h: -abs(h["weight"]))
    try:
        net_assets = float(text(root, "netAssets") or "")
    except ValueError:
        net_assets = None
    return {"report_date": text(root, "repPdDate"), "net_assets": net_assets,
            "holdings_count": len(holdings), "holdings": holdings[:top], "holding_rows": details[:max(top, HOLDING_ROWS)]}


def nport_holdings(ticker: str, *, series_table: dict | None = None) -> dict | None:
    """Latest N-PORT facts for one ticker; ``series_table`` (ticker -> series) avoids refetching the
    fund ticker list when many tickers are read in one run. Raises nothing; None means unknown."""
    try:
        if series_table is not None:
            series = series_table.get(ticker.strip().upper())
            return _from_series(series) if series else None
        found = _series_for(ticker.strip().upper())
        if not found:
            return None  # not a registered fund series in SEC's ticker list
        return _from_series(found[1])
    except Exception as e:  # noqa: BLE001 - optional evidence; the report says unknown
        logger.warning("SEC N-PORT holdings unavailable for %s: %s", ticker, e)
        return None


def _from_series(series: str) -> dict | None:
    directory = _latest_filing_dir(series)
    return parse_nport(_get(directory + "/primary_doc.xml", max_bytes=_NPORT_MAX_BYTES, timeout=60), series) if directory else None


def series_table() -> dict:
    """Every registered fund ticker -> series id, from one SEC request (raises on failure)."""
    table = json.loads(_get(_TICKERS_URL))
    fields = table.get("fields") or []
    out = {}
    for row in table.get("data") or []:
        item = dict(zip(fields, row))
        if item.get("symbol") and item.get("seriesId"):
            out[str(item["symbol"]).upper()] = str(item["seriesId"])
    return out

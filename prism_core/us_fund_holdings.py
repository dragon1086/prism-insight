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
_SERIES_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={series}"
               "&type=NPORT-P&dateb=&owner=include&count=5&output=atom")


def _get(url: str) -> bytes:
    from prism_core.us_official_company_sources import _fetch

    return _fetch(url, timeout=15)[0]


def _series_for(ticker: str):
    table = json.loads(_get(_TICKERS_URL))
    fields = table.get("fields") or []
    for row in table.get("data") or []:
        item = dict(zip(fields, row))
        if str(item.get("symbol", "")).upper() == ticker:
            return int(item["cik"]), str(item["seriesId"])
    return None


def _latest_filing_dir(series: str) -> str | None:
    feed = _get(_SERIES_URL.format(series=series)).decode("utf-8", "replace")
    match = re.search(r"<filing-href>\s*(https://www\.sec\.gov/Archives/edgar/data/[^<\s]+)\s*</filing-href>", feed)
    return match.group(1).rsplit("/", 1)[0] if match else None


def parse_nport(xml: bytes, series: str, top: int = 10) -> dict | None:
    """Net assets, report date and the largest holdings of one N-PORT primary document."""
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))

    def text(node, name):
        found = node.xpath(f".//*[local-name()='{name}']")
        return found[0].text.strip() if found and found[0].text else None

    if text(root, "seriesId") != series:
        return None
    holdings = []
    for item in root.xpath(".//*[local-name()='invstOrSec']"):
        try:
            weight = float(text(item, "pctVal") or "")
        except ValueError:
            continue
        name = text(item, "name") or text(item, "title")
        if name:
            holdings.append((name, weight))
    holdings.sort(key=lambda h: -abs(h[1]))
    try:
        net_assets = float(text(root, "netAssets") or "")
    except ValueError:
        net_assets = None
    return {"report_date": text(root, "repPdDate"), "net_assets": net_assets,
            "holdings_count": len(holdings), "holdings": holdings[:top]}


def nport_holdings(ticker: str) -> dict | None:
    try:
        found = _series_for(ticker.strip().upper())
        if not found:
            return None  # not a registered fund series in SEC's ticker list
        _, series = found
        directory = _latest_filing_dir(series)
        return parse_nport(_get(directory + "/primary_doc.xml"), series) if directory else None
    except Exception as e:  # noqa: BLE001 - optional evidence; the report says unknown
        logger.warning("SEC N-PORT holdings unavailable for %s: %s", ticker, e)
        return None

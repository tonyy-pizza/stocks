#!/usr/bin/env python3
"""SEC Form 4 insider filings: fetch, parse, aggregate.

Why this module exists
----------------------
se.py's insider_conviction() reads Yahoo's `insider_purchases` summary, which
counts SHARES over six months and cannot tell an open-market purchase from an
award, an option exercise, tax withholding or a gift. Only an open-market
purchase carries information: it is the one case where an insider spends their
own cash at the market price. This module reads the actual Form 4 filings so
that distinction can be made.

It is informational. Nothing here feeds a composite score.

Layout
------
Pure functions take XML text and return records, so the whole parser and the
whole aggregator test offline against saved fixtures with no network. The
network functions are thin wrappers at the bottom, and they are the only part
that imports market_data.

Point-in-time
-------------
Every record carries `filed_at`, the filing's acceptance time, which is when
the fact became public. `insider_activity(records, as_of=...)` ignores
anything filed after `as_of`, so "what had insiders publicly done as of date
T" is answerable from the cache. The cache is append-only: an amendment is
stored as a NEW record referencing the one it amends, never as an overwrite.
A later backtest depends on both of those properties.

Sources verified against SEC documentation (2026-12-10)
------------------------------------------------------
- Fair access and the declared User-Agent: sec.gov/os/accessing-edgar-data
  ("Please declare your user agent in request headers", sample shape
  "Sample Company Name AdminContact@<sample company domain>.com") and the
  Webmaster FAQ. Note: the pages show the contact email only in a SAMPLE; they
  do not state in words that an email is mandatory.
- Rate ceiling: "Current max request rate: 10 requests/second", and "SEC
  reserves the right to limit request rates to preserve fair access".
- Ticker -> CIK: https://www.sec.gov/files/company_tickers.json
- Filing history: https://data.sec.gov/submissions/CIK##########.json, where
  the CIK is "the entity's 10-digit central index key (CIK), including
  leading zeros".
- Archive path for a filing's documents:
  /Archives/edgar/data/<cik>/<accession-no-dashes>/<document>. CIKs in the
  documented examples are NOT zero-padded here. Each accession directory also
  serves index.json "to assist in automated crawling".
- Ownership forms 3/4/5 submitted after 10:00 p.m. ET are disseminated the
  next business day, so acceptance time and public-visibility time can differ
  by a day. filed_at uses the acceptance time, which is the earlier of the
  two and therefore the conservative choice for a backtest.
"""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

# ─── TRANSACTION CODES ─────────────────────────────────────────────────────
# Form 4 Table I / Table II transaction codes. Only P and S on the
# NON-DERIVATIVE table are open-market trades.

#: Open-market purchase: the insider paid cash at the market price.
CODE_BUY = "P"
#: Open-market sale.
CODE_SELL = "S"
OPEN_MARKET_CODES = (CODE_BUY, CODE_SELL)

#: Codes that mean an option/derivative was exercised or converted. A sale on
#: the same day by the same person is then almost always the cash leg of a
#: cashless exercise, not a decision to reduce exposure.
EXERCISE_CODES = ("M", "X", "C")

#: Why each excluded code is excluded, for the report's "excluded" breakdown.
#: Anything not listed here is excluded too and shown under its own letter.
EXCLUDED_CODE_MEANING = {
    "A": "grant or award",
    "M": "option exercise",
    "X": "in-the-money derivative exercise",
    "C": "conversion of a derivative",
    "F": "shares delivered to cover tax withholding",
    "G": "gift",
    "D": "disposition to the issuer",
    "J": "other (filer-described)",
    "I": "discretionary transaction",
    "E": "expiration of a short derivative position",
    "H": "expiration of a long derivative position",
    "O": "out-of-the-money derivative exercise",
    "S": "open-market sale",
    "P": "open-market purchase",
    "U": "tender of shares in a change-of-control transaction",
    "W": "acquisition or disposition by will or laws of descent",
    "Z": "deposit into or withdrawal from a voting trust",
    "L": "small acquisition",
    "K": "transaction in equity swap or similar instrument",
}

# ─── 10b5-1 PLAN FLAG ──────────────────────────────────────────────────────
# The SEC's December 2022 amendments added a Form 4 checkbox stating that a
# trade was made under a Rule 10b5-1 plan. Rather than hard-code an element
# name, the parser finds ANY element whose tag contains "10b5" (case
# insensitive) and records the literal tag it matched, so the element name is
# reported by the data instead of assumed. See `plan_flag_element` on each
# record and `parse_report()`.
PLAN_FLAG_PATTERN = re.compile(r"10b5", re.IGNORECASE)

#: Filings made before this date have no checkbox at all, so the absence of
#: the element means "not disclosed", not "not a plan". The amendments' Form
#: 4/5 checkbox applies to filings made on or after 2023-04-01.
PLAN_FLAG_FIRST_DATE = date(2023, 4, 1)

PLAN_PLANNED = "planned"
PLAN_NOT_PLANNED = "not_planned"
PLAN_UNKNOWN = "plan_unknown"

# ─── ROLES ─────────────────────────────────────────────────────────────────
#: A CEO/CFO buying is the strongest single-person signal; a director buying a
#: token amount is the weakest. Titles are free text on Form 4, so these are
#: patterns, matched against a lowercased, punctuation-stripped title.
CEO_PATTERNS = (r"\bceo\b", r"chief executive")
CFO_PATTERNS = (r"\bcfo\b", r"chief financial", r"principal financial officer")

ROLE_CEO_CFO = "ceo_cfo"
ROLE_OFFICER = "other_officer"
ROLE_DIRECTOR = "director"
ROLE_TEN_PCT = "ten_pct_owner"
ROLE_OTHER = "other"
ROLES = (ROLE_CEO_CFO, ROLE_OFFICER, ROLE_DIRECTOR, ROLE_TEN_PCT, ROLE_OTHER)

# ─── STATES ────────────────────────────────────────────────────────────────
STATE_COMPUTED = "computed"
STATE_NO_ACTIVITY = "no_activity"
STATE_NOT_COVERED = "not_covered"
STATE_UNAVAILABLE = "unavailable"

SOURCE_SEC = "sec_form4"
SOURCE_YAHOO = "yahoo_summary"

#: Yahoo's suffixes for Canadian venues, same list and order as
#: stocks_common.CAD_SUFFIXES: Toronto, TSX Venture, the CSE, Cboe Canada.
#: A name on one of these does not file Form 4, so it is `not_covered`
#: rather than "no data".
CAD_SUFFIXES = (".TO", ".V", ".CN", ".NE")

#: Other non-US suffixes worth naming, so the message can say which market.
#: Not exhaustive: any ticker with a dot suffix that is not a US listing is
#: treated as not covered.
FOREIGN_SUFFIX_MARKETS = {
    ".TO": "Toronto", ".V": "TSX Venture", ".CN": "CSE", ".NE": "Cboe Canada",
    ".L": "London", ".PA": "Paris", ".DE": "Xetra", ".F": "Frankfurt",
    ".AS": "Amsterdam", ".BR": "Brussels", ".MI": "Milan", ".MC": "Madrid",
    ".ST": "Stockholm", ".OL": "Oslo", ".CO": "Copenhagen", ".HE": "Helsinki",
    ".SW": "Swiss", ".VI": "Vienna", ".LS": "Lisbon", ".IR": "Ireland",
    ".HK": "Hong Kong", ".T": "Tokyo", ".KS": "Korea", ".TW": "Taiwan",
    ".AX": "Australia", ".NZ": "New Zealand", ".SI": "Singapore",
    ".BO": "Bombay", ".NS": "India", ".SA": "Sao Paulo", ".MX": "Mexico",
    ".JO": "Johannesburg", ".TA": "Tel Aviv", ".IS": "Istanbul",
}


# ═══════════════════════════════════════════════════════════════════════════
# PURE HELPERS
# ═══════════════════════════════════════════════════════════════════════════

def _localname(tag: str) -> str:
    """Strip any XML namespace. Ownership XML is normally un-namespaced, but
    a namespaced document must not silently parse to nothing."""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find(node, *names):
    """First direct-or-nested child whose localname matches any of `names`."""
    if node is None:
        return None
    wanted = {n.lower() for n in names}
    for el in node.iter():
        if _localname(el.tag).lower() in wanted:
            return el
    return None


def _text(node) -> Optional[str]:
    """Text of a node, or of its <value> child, which is how Form 4 wraps
    most scalars. Returns None for missing or blank."""
    if node is None:
        return None
    val = None
    for el in node.iter():
        if _localname(el.tag).lower() == "value":
            val = el.text
            break
    if val is None:
        val = node.text
    if val is None:
        return None
    val = val.strip()
    return val or None


def _val(node, *names) -> Optional[str]:
    return _text(_find(node, *names))


def _num(text) -> Optional[float]:
    """Float or None. Never raises, never returns NaN."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        f = float(text)
        return None if f != f else f
    s = str(text).strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _flag(text) -> Optional[bool]:
    """Form 4 booleans are 1/0, true/false, or Y/N."""
    if text is None:
        return None
    s = str(text).strip().lower()
    if s in ("1", "true", "yes", "y"):
        return True
    if s in ("0", "false", "no", "n"):
        return False
    return None


def _as_date(value) -> Optional[date]:
    """Accept a date, a datetime, or an ISO-ish string. None on anything else."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        pass
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _as_dt(value) -> Optional[datetime]:
    """Timezone-aware datetime in UTC, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace("Z", "+00:00")
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            d = _as_date(s)
            if d is None:
                return None
            dt = datetime(d.year, d.month, d.day)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def classify_role(is_officer, is_director, is_ten_pct, officer_title) -> str:
    """One role per person, most informative first.

    A CEO who is also a director is counted as CEO; a director who is not an
    officer is a director. Precedence, not set membership, because the report
    shows one row per person.
    """
    title = re.sub(r"[^a-z0-9 ]+", " ", (officer_title or "").lower())
    if is_officer or title.strip():
        for pat in CEO_PATTERNS + CFO_PATTERNS:
            if re.search(pat, title):
                return ROLE_CEO_CFO
    if is_officer:
        return ROLE_OFFICER
    if is_director:
        return ROLE_DIRECTOR
    if is_ten_pct:
        return ROLE_TEN_PCT
    return ROLE_OTHER


# ═══════════════════════════════════════════════════════════════════════════
# PARSING  (pure: XML text in, records out)
# ═══════════════════════════════════════════════════════════════════════════

def parse_report(xml_text: str,
                 ticker: Optional[str] = None,
                 accession: Optional[str] = None,
                 filed_at: Optional[Any] = None) -> dict:
    """Parse one Form 4 (or 3/5) ownership XML document.

    Returns {"records": [...], "meta": {...}}. Never raises on malformed
    input: on a parse failure it returns an empty record list and
    meta["error"] set, because one bad filing must not take out a run.

    `filed_at` is the filing's acceptance time, which the XML does not carry
    -- it comes from the submissions index. Passed through onto every record.
    """
    meta: dict = {"accession": accession, "ticker": ticker,
                  "error": None, "plan_flag_elements": [],
                  "document_type": None, "period_of_report": None,
                  "owners": [], "issuer_cik": None, "issuer_name": None,
                  "issuer_symbol": None, "n_non_derivative": 0,
                  "n_derivative": 0}

    if not xml_text or not str(xml_text).strip():
        meta["error"] = "empty document"
        return {"records": [], "meta": meta}

    try:
        root = ET.fromstring(str(xml_text).strip())
    except ET.ParseError as e:
        meta["error"] = f"xml parse error: {e}"
        return {"records": [], "meta": meta}

    doc_type = _val(root, "documentType") or ""
    meta["document_type"] = doc_type
    period = _as_date(_val(root, "periodOfReport"))
    meta["period_of_report"] = period.isoformat() if period else None

    issuer = _find(root, "issuer")
    issuer_cik = _val(issuer, "issuerCik")
    issuer_cik = str(int(issuer_cik)) if (issuer_cik or "").strip().isdigit() else issuer_cik
    meta["issuer_cik"] = issuer_cik
    meta["issuer_name"] = _val(issuer, "issuerName")
    meta["issuer_symbol"] = _val(issuer, "issuerTradingSymbol")
    symbol = (ticker or meta["issuer_symbol"] or "").upper() or None

    # ── reporting owners ──────────────────────────────────────────────────
    # A filing can carry several. The transaction tables are reported ONCE
    # regardless, so owners are collected here and attached to every record;
    # "distinct insiders" counts owners, transaction counts do not.
    owners = []
    for ro in root.iter():
        if _localname(ro.tag).lower() != "reportingowner":
            continue
        oid = _find(ro, "reportingOwnerId")
        rel = _find(ro, "reportingOwnerRelationship")
        cik = _val(oid, "rptOwnerCik")
        cik = str(int(cik)) if (cik or "").strip().isdigit() else cik
        is_officer = _flag(_val(rel, "isOfficer")) or False
        is_director = _flag(_val(rel, "isDirector")) or False
        is_ten = _flag(_val(rel, "isTenPercentOwner")) or False
        title = _val(rel, "officerTitle")
        owners.append({
            "insider_cik": cik,
            "insider_name": _val(oid, "rptOwnerName"),
            "is_officer": is_officer,
            "is_director": is_director,
            "is_ten_pct_owner": is_ten,
            "officer_title": title,
            "role": classify_role(is_officer, is_director, is_ten, title),
        })
    meta["owners"] = owners

    primary = owners[0] if owners else {
        "insider_cik": None, "insider_name": None, "is_officer": False,
        "is_director": False, "is_ten_pct_owner": False,
        "officer_title": None, "role": ROLE_OTHER}
    owner_ciks = [o["insider_cik"] for o in owners if o["insider_cik"]]

    filed_dt = _as_dt(filed_at)
    filed_d = filed_dt.date() if filed_dt else None

    records = []
    for table_tag, table_name in (("nonDerivativeTransaction", "non_derivative"),
                                  ("derivativeTransaction", "derivative")):
        for tx in root.iter():
            if _localname(tx.tag).lower() != table_tag.lower():
                continue
            if table_name == "non_derivative":
                meta["n_non_derivative"] += 1
            else:
                meta["n_derivative"] += 1

            coding = _find(tx, "transactionCoding")
            code = (_val(coding, "transactionCode") or "").strip().upper() or None

            # ── 10b5-1: find the element rather than assume its name ──────
            plan_el_name = None
            plan_raw = None
            for el in (coding if coding is not None else tx).iter():
                name = _localname(el.tag)
                if PLAN_FLAG_PATTERN.search(name):
                    plan_el_name = name
                    plan_raw = _text(el)
                    if plan_raw is None:
                        plan_raw = (el.text or "").strip() or None
                    break
            if plan_el_name and plan_el_name not in meta["plan_flag_elements"]:
                meta["plan_flag_elements"].append(plan_el_name)

            planned = _flag(plan_raw)
            if planned is True:
                plan_flag = PLAN_PLANNED
            elif planned is False:
                plan_flag = PLAN_NOT_PLANNED
            elif filed_d is not None and filed_d >= PLAN_FLAG_FIRST_DATE:
                # Checkbox existed and was left unchecked.
                plan_flag = PLAN_NOT_PLANNED
            else:
                plan_flag = PLAN_UNKNOWN

            amounts = _find(tx, "transactionAmounts")
            shares = _num(_val(amounts, "transactionShares"))
            price = _num(_val(amounts, "transactionPricePerShare"))
            acq_disp = (_val(amounts, "transactionAcquiredDisposedCode") or "").strip().upper() or None

            # usd is None when price is missing OR zero. A zero would silently
            # drag a total down and read as "they bought nothing", which is a
            # different claim from "the price is not on the filing".
            usd = None
            if shares is not None and price not in (None, 0):
                usd = shares * price

            post = _find(tx, "postTransactionAmounts")
            post_holdings = _num(_val(post, "sharesOwnedFollowingTransaction"))

            nature = _find(tx, "ownershipNature")
            ownership = (_val(nature, "directOrIndirectOwnership") or "").strip().upper() or None

            tx_date = _as_date(_val(_find(tx, "transactionDate"), "value") or
                               _val(tx, "transactionDate"))

            records.append({
                "ticker": symbol,
                "cik": issuer_cik,
                "filing_accession": accession,
                "filed_at": filed_dt.isoformat() if filed_dt else None,
                "transaction_date": tx_date.isoformat() if tx_date else None,
                "insider_cik": primary["insider_cik"],
                "insider_name": primary["insider_name"],
                "is_officer": primary["is_officer"],
                "officer_title": primary["officer_title"],
                "is_director": primary["is_director"],
                "is_ten_pct_owner": primary["is_ten_pct_owner"],
                "role": primary["role"],
                "code": code,
                "shares": shares,
                "price": price,
                "usd": usd,
                "ownership": ownership,
                "post_holdings": post_holdings,
                "plan_flag": plan_flag,
                "plan_flag_element": plan_el_name,
                "exercise_related": False,   # set by link_exercises()
                "amends": None,              # set by link_amendments()
                "superseded_by": None,       # set by link_amendments()
                # context, not part of the spec's field list but needed to
                # count transactions once while counting owners separately
                "table": table_name,
                "acquired_disposed": acq_disp,
                "document_type": doc_type or None,
                "period_of_report": period.isoformat() if period else None,
                "insider_ciks": owner_ciks,
                "insider_names": [o["insider_name"] for o in owners],
                "n_owners": len(owners),
                "security_title": _val(_find(tx, "securityTitle"), "value"),
            })

    return {"records": records, "meta": meta}


def link_exercises(records: list) -> list:
    """Mark sales that are the cash leg of a same-day option exercise.

    A sale on the same date as an exercise by the same person is a cashless
    exercise, not a decision to reduce exposure, so it is reported separately
    and kept out of the discretionary figure. Matching is on (person, date),
    and "same person" means the filings share at least one reporting-owner
    CIK, so a joint filing still matches.

    Mutates and returns `records`.
    """
    exercise_days: dict[str, set] = {}
    for r in records:
        if r.get("code") in EXERCISE_CODES and r.get("transaction_date"):
            for cik in (r.get("insider_ciks") or [r.get("insider_cik")]):
                if cik:
                    exercise_days.setdefault(cik, set()).add(r["transaction_date"])

    for r in records:
        if r.get("code") != CODE_SELL or not r.get("transaction_date"):
            continue
        for cik in (r.get("insider_ciks") or [r.get("insider_cik")]):
            if cik and r["transaction_date"] in exercise_days.get(cik, ()):
                r["exercise_related"] = True
                break
    return records


def _amend_key(record) -> tuple:
    """What makes two filings the same report: same issuer, same reporting
    owners, same period. The ownership XML carries no reference to the
    accession a 4/A amends, so this is the only link available.
    """
    return (record.get("cik"),
            tuple(sorted(record.get("insider_ciks") or
                         ([record.get("insider_cik")] if record.get("insider_cik") else []))),
            record.get("period_of_report"))


def link_amendments(records: list) -> list:
    """Point each amended record at the amendment that replaces it.

    Form 4/A replaces the original rather than adding to it. EDGAR does not
    put the amended accession in the XML, so filings are matched on issuer +
    reporting owners + period of report, and the LATEST filing for a key
    wins. Both records stay in the cache; aggregation drops the superseded
    one. Heuristic, and deliberately conservative: it only ever links a
    document whose type ends in "/A".

    Mutates and returns `records`.
    """
    by_key: dict[tuple, list] = {}
    for r in records:
        by_key.setdefault(_amend_key(r), []).append(r)

    def _order(rec):
        return (_as_dt(rec.get("filed_at")) or datetime.min.replace(tzinfo=timezone.utc),
                rec.get("filing_accession") or "")

    for key, group in by_key.items():
        amendments = {r.get("filing_accession") for r in group
                      if (r.get("document_type") or "").endswith("/A")}
        if not amendments:
            continue
        accs = {r.get("filing_accession") for r in group}
        if len(accs) < 2:
            continue   # an amendment with no original on hand: nothing to link

        # The winner is the LATEST AMENDMENT, not simply the latest filing. An
        # amendment is often accepted in the same second as the filing it
        # corrects, and ordering on time alone then lets the original win the
        # tie and survive -- which is exactly backwards.
        latest_amendment = max(
            (r for r in group if r.get("filing_accession") in amendments),
            key=_order)
        winner = latest_amendment.get("filing_accession")

        superseded = sorted((a for a in accs if a != winner),
                            key=lambda a: _order(next(x for x in group
                                                      if x.get("filing_accession") == a)))
        for r in group:
            acc = r.get("filing_accession")
            if acc == winner:
                r["amends"] = superseded[-1] if superseded else None
            else:
                r["superseded_by"] = winner
    return records


def parse_many(documents: Iterable[dict]) -> dict:
    """Parse a batch of filings and link exercises and amendments across them.

    `documents` is an iterable of
    {"xml": <text>, "accession": ..., "filed_at": ..., "ticker": ...}.
    Returns {"records": [...], "metas": [...], "errors": [...]}.
    """
    records: list = []
    metas: list = []
    errors: list = []
    for doc in documents:
        out = parse_report(doc.get("xml"), ticker=doc.get("ticker"),
                           accession=doc.get("accession"),
                           filed_at=doc.get("filed_at"))
        metas.append(out["meta"])
        if out["meta"].get("error"):
            errors.append({"accession": doc.get("accession"),
                           "error": out["meta"]["error"]})
        records.extend(out["records"])
    link_exercises(records)
    link_amendments(records)
    return {"records": records, "metas": metas, "errors": errors}


# ═══════════════════════════════════════════════════════════════════════════
# AGGREGATION  (pure: records in, summary out)
# ═══════════════════════════════════════════════════════════════════════════

def _window_bounds(as_of, lookback_days):
    end = _as_date(as_of) or date.today()
    return end - timedelta(days=int(lookback_days)), end


def _distinct(records) -> int:
    """Distinct insiders, keyed on CIK and never on the name string. Two
    filings spell the same person differently ("COOK TIMOTHY D" vs "Cook
    Timothy Donald"); the CIK is the identity."""
    ciks = set()
    unknown = 0
    for r in records:
        got = [c for c in (r.get("insider_ciks") or [r.get("insider_cik")]) if c]
        if got:
            ciks.update(got)
        else:
            unknown += 1
    return len(ciks) + unknown


def _side(records, min_usd=None) -> dict:
    """Summarize one side (purchases, or one class of sale).

    `min_usd` drops transactions below the threshold from the counted
    figures. A transaction whose USD is unknown is NEVER dropped by the
    threshold -- we cannot show that it is small -- but it is counted under
    `usd_unknown` so the total is never read as complete.
    """
    counted, small = [], []
    for r in records:
        usd = r.get("usd")
        if min_usd is not None and usd is not None and usd < min_usd:
            small.append(r)
        else:
            counted.append(r)

    total = sum(r["usd"] for r in counted if r.get("usd") is not None)
    unknown = sum(1 for r in counted if r.get("usd") is None)
    shares = sum(r["shares"] for r in counted if r.get("shares") is not None)

    by_role_tx = {k: 0 for k in ROLES}
    by_role_insiders: dict[str, set] = {k: set() for k in ROLES}
    for r in counted:
        role = r.get("role") or ROLE_OTHER
        by_role_tx[role] = by_role_tx.get(role, 0) + 1
        cik = r.get("insider_cik")
        if cik:
            by_role_insiders.setdefault(role, set()).add(cik)

    largest = None
    with_usd = [r for r in counted if r.get("usd") is not None]
    if with_usd:
        top = max(with_usd, key=lambda r: r["usd"])
        pre = None
        if top.get("post_holdings") is not None and top.get("shares") is not None:
            if top.get("code") == CODE_BUY:
                pre = top["post_holdings"] - top["shares"]
            else:
                pre = top["post_holdings"] + top["shares"]
        pct = None
        if pre and pre > 0 and top.get("shares"):
            # Signed: a sale shrinks the holding. An unsigned figure reads as
            # "+7% of their holding" on a disposal, which is the opposite of
            # what happened.
            pct = top["shares"] / pre
            if top.get("code") != CODE_BUY:
                pct = -pct
        largest = {
            "insider_name": top.get("insider_name"),
            "insider_cik": top.get("insider_cik"),
            "role": top.get("role"),
            "officer_title": top.get("officer_title"),
            "usd": top["usd"],
            "shares": top.get("shares"),
            "price": top.get("price"),
            "transaction_date": top.get("transaction_date"),
            "post_holdings": top.get("post_holdings"),
            "holdings_change_pct": pct,
        }

    return {
        "transactions": len(counted),
        "distinct_insiders": _distinct(counted),
        "usd_total": total if with_usd else None,
        "usd_unknown": unknown,
        "shares_total": shares or None,
        "largest": largest,
        "by_role": {k: v for k, v in by_role_tx.items() if v},
        "by_role_insiders": {k: len(v) for k, v in by_role_insiders.items() if v},
        "below_threshold": {
            "transactions": len(small),
            "usd_total": (sum(r["usd"] for r in small if r.get("usd") is not None)
                          if small else None),
        },
    }


def _cluster(records, min_buyers, window_days, min_usd=None) -> dict:
    """Did `min_buyers` different insiders trade inside any `window_days` window?

    Sliding window over transaction dates. The window is inclusive of both
    ends and measured in days, so "3 buyers in 30 days" means the first and
    last purchase are at most 30 days apart. Three purchases by ONE person is
    not a cluster -- insiders are counted, not transactions.
    """
    dated = [r for r in records if r.get("transaction_date") and
             (r.get("insider_ciks") or r.get("insider_cik"))]
    dated.sort(key=lambda r: r["transaction_date"])
    best = {"found": False, "buyers": 0, "window_start": None,
            "window_end": None, "usd": None}

    for i, start in enumerate(dated):
        d0 = _as_date(start["transaction_date"])
        if d0 is None:
            continue
        inside = []
        for r in dated[i:]:
            d = _as_date(r["transaction_date"])
            if d is None or (d - d0).days > window_days:
                break
            inside.append(r)
        ciks = set()
        for r in inside:
            ciks.update(c for c in (r.get("insider_ciks") or
                                    [r.get("insider_cik")]) if c)
        usd = sum(r["usd"] for r in inside if r.get("usd") is not None) or None
        if len(ciks) > best["buyers"]:
            best = {"found": False, "buyers": len(ciks),
                    "window_start": start["transaction_date"],
                    "window_end": inside[-1]["transaction_date"] if inside else None,
                    "usd": usd}
        if len(ciks) >= min_buyers and (min_usd is None or (usd or 0) >= min_usd):
            return {"found": True, "buyers": len(ciks),
                    "window_start": start["transaction_date"],
                    "window_end": inside[-1]["transaction_date"] if inside else None,
                    "usd": usd}
    return best


def insider_activity(records: Iterable[dict],
                     as_of=None,
                     lookback_days: int = 180,
                     min_purchase_usd: Optional[float] = None,
                     cluster_min_buyers: int = 3,
                     cluster_window_days: int = 30,
                     sell_cluster_min: int = 3,
                     sell_cluster_min_usd: Optional[float] = None,
                     state: str = STATE_COMPUTED,
                     source: str = SOURCE_SEC,
                     message: Optional[str] = None,
                     ticker: Optional[str] = None) -> dict:
    """Aggregate parsed Form 4 records into the summary the report shows.

    Point-in-time: only records with `filed_at` <= `as_of` are used, and the
    transaction date must fall inside the lookback window. A filing accepted
    after `as_of` is invisible even when its transaction date is inside the
    window -- that is the whole point, because on `as_of` nobody knew about it.

    Returns a JSON-serializable dict. Never raises.
    """
    win_start, win_end = _window_bounds(as_of, lookback_days)
    # A bare date means the END of that day: "as of 1 December" includes a
    # filing accepted at 22:30 on 1 December. Only an explicit datetime cuts
    # the day short.
    if isinstance(as_of, datetime):
        as_of_dt = _as_dt(as_of)
    else:
        as_of_dt = datetime.combine(win_end, datetime.max.time(),
                                    tzinfo=timezone.utc)

    summary: dict = {
        "state": state,
        "source": source,
        "message": message,
        "ticker": ticker,
        "as_of": win_end.isoformat(),
        "lookback_days": int(lookback_days),
        "window_start": win_start.isoformat(),
        "window_end": win_end.isoformat(),
        "purchases": None,
        "sales_discretionary": None,
        "sales_planned": None,
        "sales_exercise_related": None,
        "excluded": {},
        "excluded_total": 0,
        "cluster_buying": False,
        "cluster_buying_detail": None,
        "cluster_selling": False,
        "cluster_selling_detail": None,
        "filings_considered": 0,
        "transactions_considered": 0,
        "thresholds": {
            "min_purchase_usd": min_purchase_usd,
            "cluster_min_buyers": cluster_min_buyers,
            "cluster_window_days": cluster_window_days,
            "sell_cluster_min": sell_cluster_min,
            "sell_cluster_min_usd": sell_cluster_min_usd,
        },
    }

    if state in (STATE_NOT_COVERED, STATE_UNAVAILABLE):
        return summary

    try:
        rows = list(records or [])
    except Exception:
        rows = []

    # ── point-in-time filter ──────────────────────────────────────────────
    visible = []
    for r in rows:
        fdt = _as_dt(r.get("filed_at"))
        if fdt is not None and as_of_dt is not None and fdt > as_of_dt:
            continue
        visible.append(r)

    # ── amendments replace originals ──────────────────────────────────────
    # Recomputed over the VISIBLE set: as of a date before the amendment was
    # filed, the original was still the live report.
    live_accessions = {r.get("filing_accession") for r in visible}
    kept = [r for r in visible
            if not (r.get("superseded_by") and r["superseded_by"] in live_accessions)]

    # ── lookback window on the transaction date ───────────────────────────
    in_window = []
    for r in kept:
        d = _as_date(r.get("transaction_date"))
        if d is None or not (win_start <= d <= win_end):
            continue
        in_window.append(r)

    summary["filings_considered"] = len({r.get("filing_accession")
                                         for r in in_window if r.get("filing_accession")})
    summary["transactions_considered"] = len(in_window)

    # ── split ─────────────────────────────────────────────────────────────
    non_deriv = [r for r in in_window if r.get("table") == "non_derivative"]
    open_market = [r for r in non_deriv if r.get("code") in OPEN_MARKET_CODES]
    # Identity, not equality: one filing can carry two genuinely distinct
    # rows with identical values, and `r not in open_market` would drop the
    # second as a duplicate of the first.
    open_ids = {id(r) for r in open_market}
    excluded = [r for r in in_window if id(r) not in open_ids]

    buys = [r for r in open_market if r.get("code") == CODE_BUY]
    sells = [r for r in open_market if r.get("code") == CODE_SELL]

    sells_exercise = [r for r in sells if r.get("exercise_related")]
    rest = [r for r in sells if not r.get("exercise_related")]
    sells_planned = [r for r in rest if r.get("plan_flag") == PLAN_PLANNED]
    sells_disc = [r for r in rest if r.get("plan_flag") != PLAN_PLANNED]

    summary["purchases"] = _side(buys, min_usd=min_purchase_usd)
    summary["sales_discretionary"] = _side(sells_disc)
    summary["sales_planned"] = _side(sells_planned)
    summary["sales_exercise_related"] = _side(sells_exercise)

    # ── excluded, by code ─────────────────────────────────────────────────
    by_code: dict[str, int] = {}
    for r in excluded:
        key = r.get("code") or "?"
        if r.get("table") == "derivative":
            key = f"{key} (derivative)"
        by_code[key] = by_code.get(key, 0) + 1
    summary["excluded"] = dict(sorted(by_code.items()))
    summary["excluded_total"] = len(excluded)

    # ── clusters ──────────────────────────────────────────────────────────
    # Buy clusters use the purchases that count toward the verdict, so a
    # handful of token director buys cannot manufacture one.
    counting_buys = [r for r in buys
                     if min_purchase_usd is None or r.get("usd") is None
                     or r["usd"] >= min_purchase_usd]
    cb = _cluster(counting_buys, cluster_min_buyers, cluster_window_days)
    summary["cluster_buying"] = cb["found"]
    summary["cluster_buying_detail"] = cb

    cs = _cluster(sells_disc, sell_cluster_min, cluster_window_days,
                  min_usd=sell_cluster_min_usd)
    summary["cluster_selling"] = cs["found"]
    summary["cluster_selling_detail"] = cs

    # ── state ─────────────────────────────────────────────────────────────
    if state == STATE_COMPUTED and not open_market:
        summary["state"] = STATE_NO_ACTIVITY
        if not summary["message"]:
            summary["message"] = (f"No open-market purchases or sales in the "
                                  f"last {int(lookback_days)} days")

    return summary


# ═══════════════════════════════════════════════════════════════════════════
# COVERAGE
# ═══════════════════════════════════════════════════════════════════════════

def foreign_suffix(ticker: str) -> Optional[str]:
    """The exchange suffix on a ticker, or None for a plain US listing."""
    if not ticker:
        return None
    t = str(ticker).upper().strip()
    if "." not in t:
        return None
    suffix = t[t.rfind("."):]
    return suffix if len(suffix) > 1 else None


def coverage_state(ticker: str) -> Optional[dict]:
    """`not_covered` for a ticker that cannot file Form 4, else None.

    Form 4 is a US requirement. A Canadian or other foreign listing not being
    there is a fact about the filing regime, not missing data, and the report
    must not call it "no data" or "no activity".
    """
    suffix = foreign_suffix(ticker)
    if suffix is None:
        return None
    market = FOREIGN_SUFFIX_MARKETS.get(suffix)
    where = f" ({market} listing)" if market else ""
    return {
        "state": STATE_NOT_COVERED,
        "suffix": suffix,
        "market": market,
        "message": f"Not covered by Form 4 (US filings only){where}",
    }


# ═══════════════════════════════════════════════════════════════════════════
# NETWORK  (the only part that touches the SEC or market_data)
# ═══════════════════════════════════════════════════════════════════════════

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
SEC_ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"

#: The SEC documents a 10 req/sec ceiling and reserves the right to throttle.
#: Nowhere near it: a batch run wants a handful of requests per ticker, and
#: being slow costs nothing when the filing list is cached for a day.
SEC_MIN_GAP_SECONDS = float(os.environ.get("SEC_MIN_GAP", "0.4"))

#: The filing list changes when a new Form 4 arrives, so one day. Parsed
#: filings are immutable once accepted -- an amendment is a new accession,
#: never an edit -- so they are cached for a year.
TTL_FILING_LIST = 24 * 60 * 60
TTL_FILING = 365 * 24 * 60 * 60

#: How many of a company's most recent Form 4 filings to pull. A busy large
#: cap files several hundred a year; the lookback window is what matters, and
#: this is only a ceiling so one pathological name cannot run away with the
#: request budget.
MAX_FILINGS_PER_TICKER = int(os.environ.get("SEC_MAX_FILINGS", "60"))

_last_request = [0.0]
_ua_warned = [False]

#: Count of actual network requests to the SEC. Incremented only inside
#: _sec_get, which is the only function here that opens a connection, so a
#: cache hit cannot inflate it. Read it with request_count() and reset it
#: with reset_request_count() to measure a batch.
_requests_made = [0]


def request_count() -> int:
    return _requests_made[0]


def reset_request_count() -> None:
    _requests_made[0] = 0


class SecUnavailable(Exception):
    """Raised inside the fetch helpers and caught at the module boundary.
    Callers of the public functions never see it."""


def user_agent() -> Optional[str]:
    """The declared User-Agent, from $SEC_USER_AGENT.

    The SEC asks automated clients to declare a User-Agent identifying the
    requester, with a contact address in its sample. That is Joey's to supply
    and is never hard-coded here: a contact string baked into a shared script
    points support mail at whoever wrote the script.
    """
    ua = (os.environ.get("SEC_USER_AGENT") or "").strip()
    return ua or None


def ua_missing_message() -> str:
    return ("SEC_USER_AGENT is not set, so SEC filings were skipped. The SEC "
            "asks automated clients to identify themselves. Set it to a name "
            "and contact address, e.g.\n"
            '    setx SEC_USER_AGENT "Joey <you@example.com>"      (Windows)\n'
            '    export SEC_USER_AGENT="Joey <you@example.com>"    (bash)')


def _sec_get(url: str, timeout: int = 30) -> bytes:
    """One paced, declared GET. Raises SecUnavailable on anything unusable.

    Uses urllib rather than market_data's session because that session
    impersonates a browser for Yahoo, which is the opposite of what the SEC
    asks for: here we want to be identifiable.
    """
    import time
    import urllib.request

    ua = user_agent()
    if not ua:
        raise SecUnavailable("SEC_USER_AGENT not set")

    gap = SEC_MIN_GAP_SECONDS - (time.time() - _last_request[0])
    if gap > 0:
        time.sleep(gap)
    _requests_made[0] += 1

    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept-Encoding": "gzip, deflate",
        "Host": url.split("/")[2],
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            encoding = resp.headers.get("Content-Encoding")
    except Exception as e:
        _last_request[0] = time.time()
        raise SecUnavailable(f"{type(e).__name__}: {e}") from e
    _last_request[0] = time.time()

    if encoding == "gzip":
        import gzip
        try:
            raw = gzip.decompress(raw)
        except OSError as e:
            raise SecUnavailable(f"bad gzip: {e}") from e

    # The SEC answers an over-quota client with an HTTP 200 or 403 carrying an
    # HTML page, not a JSON error, so the body has to be checked.
    if b"Request Rate Threshold Exceeded" in raw[:4000]:
        raise SecUnavailable("SEC rate threshold exceeded for this IP")
    return raw


def _cached(key: str, fetch, ttl: float, force_refresh: bool = False):
    """market_data.cached_fetch when the pipeline is importable, else a direct
    call. Keeping the dependency soft means this module can be dropped in and
    tested on its own, and single-ticker mode still works if market_data
    moves."""
    try:
        import market_data
    except ImportError:
        try:
            return fetch()
        except SecUnavailable:
            return None
    return market_data.cached_fetch(key, fetch, ttl,
                                    cache_type="financials",
                                    force_refresh=force_refresh)


def ticker_cik_map(force_refresh: bool = False) -> Optional[dict]:
    """The whole ticker -> CIK table, or None if it could not be fetched.

    The None matters: "the SEC refused us" and "this ticker is not in the
    table" are different facts, and collapsing them is what made the old
    report say "no insider data" for a blocked request. Callers must check
    for None BEFORE concluding anything about a ticker.
    """
    def _fetch():
        raw = _sec_get(SEC_TICKERS_URL)
        try:
            table = json.loads(raw)
        except ValueError as e:
            raise SecUnavailable(f"bad ticker JSON: {e}") from e
        mapped = {str(v.get("ticker", "")).upper(): str(v.get("cik_str"))
                  for v in table.values() if v.get("ticker")}
        if not mapped:
            raise SecUnavailable("ticker map came back empty")
        return mapped

    return _cached("sec_ticker_cik_map", _fetch, TTL_FILING_LIST,
                   force_refresh=force_refresh)


def cik_for_ticker(ticker: str, force_refresh: bool = False) -> Optional[str]:
    """SEC CIK for a US ticker, or None.

    None is ambiguous here on purpose, for the convenience of callers that do
    not care why; anything that reports a STATE must use ticker_cik_map() and
    distinguish a failed fetch from an absent ticker.
    """
    if not ticker:
        return None
    sym = str(ticker).upper().strip()
    if foreign_suffix(sym):
        return None
    table = ticker_cik_map(force_refresh=force_refresh)
    if not table:
        return None
    cik = table.get(sym)
    return str(int(cik)) if cik and str(cik).isdigit() else cik


def form4_index(ticker: str, cik: Optional[str] = None,
                force_refresh: bool = False) -> Optional[list]:
    """The company's recent Form 4 / 4/A filings, newest first.

    Each entry: {accession, form, filing_date, filed_at, document}. `filed_at`
    is the acceptance time, which is when the filing became public and
    therefore the date a backtest must use.
    """
    cik = cik or cik_for_ticker(ticker, force_refresh=force_refresh)
    if not cik:
        return None

    def _fetch():
        raw = _sec_get(SEC_SUBMISSIONS_URL.format(cik10=str(cik).zfill(10)))
        try:
            doc = json.loads(raw)
        except ValueError as e:
            raise SecUnavailable(f"bad submissions JSON: {e}") from e
        recent = (doc.get("filings") or {}).get("recent") or {}
        rows = zip(recent.get("form", []),
                   recent.get("accessionNumber", []),
                   recent.get("filingDate", []),
                   recent.get("acceptanceDateTime", []),
                   recent.get("primaryDocument", []))
        out = []
        for form, acc, fdate, accepted, primary in rows:
            if form not in ("4", "4/A"):
                continue
            out.append({"accession": acc, "form": form, "filing_date": fdate,
                        "filed_at": accepted or fdate,
                        # primaryDocument points at the XSL-rendered view
                        # (xslF345X06/form4.xml); the raw XML is the same
                        # basename in the accession directory.
                        "document": str(primary).split("/")[-1]})
        return out

    return _cached(f"sec_form4_index_{str(ticker).upper()}", _fetch,
                   TTL_FILING_LIST, force_refresh=force_refresh)


def form4_document(cik: str, accession: str, document: str,
                   force_refresh: bool = False) -> Optional[str]:
    """Raw ownership XML for one filing. Cached effectively forever."""
    acc = str(accession).replace("-", "")

    def _fetch():
        raw = _sec_get(SEC_ARCHIVE_URL.format(cik=int(cik), acc=acc, doc=document))
        return raw.decode("utf-8", "replace")

    return _cached(f"sec_form4_doc_{acc}", _fetch, TTL_FILING,
                   force_refresh=force_refresh)


# ─── per-ticker record cache (point-in-time) ───────────────────────────────

def record_cache_path(ticker: str) -> Path:
    """One file per ticker, holding every raw record ever parsed for it."""
    try:
        import market_data
        base = Path(market_data.CACHE_DIR)
    except Exception:
        base = Path(os.environ.get("STOCKS_CACHE_DIR") or
                    (Path(__file__).resolve().parent / "cache"))
    out = base / "insider"
    out.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(ticker).upper())
    return out / f"{safe}.json"


def load_records(ticker: str) -> list:
    path = record_cache_path(ticker)
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text("utf-8"))
    except Exception:
        return []
    return doc.get("records") or []


def save_records(ticker: str, records: list) -> None:
    """Merge into the per-ticker cache, keyed on accession + transaction.

    Append-only in spirit: a record for an accession already present is
    replaced (a re-parse of the same immutable filing), but an AMENDMENT
    arrives under its own accession and so is added alongside the filing it
    amends. Nothing is ever deleted, which is what makes a point-in-time
    query possible later.
    """
    path = record_cache_path(ticker)
    existing = load_records(ticker)

    def _key(r):
        return (r.get("filing_accession"), r.get("table"), r.get("code"),
                r.get("transaction_date"), r.get("shares"), r.get("price"),
                r.get("insider_cik"), r.get("security_title"))

    merged = {_key(r): r for r in existing}
    for r in records:
        merged[_key(r)] = r
    rows = list(merged.values())
    # relink across the whole history, so an amendment fetched today
    # supersedes an original fetched months ago
    link_exercises(rows)
    link_amendments(rows)
    payload = {"ticker": str(ticker).upper(),
               "updated_at": datetime.now(timezone.utc).isoformat(),
               "schema": 1, "records": rows}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1, default=str), "utf-8")
    tmp.replace(path)


def fetch_records(ticker: str, lookback_days: int = 180,
                  force_refresh: bool = False,
                  max_filings: Optional[int] = None,
                  save_documents: Optional[list] = None) -> dict:
    """Fetch, parse and cache this ticker's Form 4 records.

    Returns {"records": [...], "state": ..., "message": ..., "requests": n,
    "plan_flag_elements": [...]}. Never raises: every failure path ends in
    `unavailable` so the caller can fall back to the Yahoo summary.
    """
    out = {"records": [], "state": STATE_COMPUTED, "message": None,
           "requests": 0, "plan_flag_elements": [], "errors": []}
    started_at = request_count()

    cov = coverage_state(ticker)
    if cov:
        out["state"] = STATE_NOT_COVERED
        out["message"] = cov["message"]
        return out

    if not user_agent():
        out["state"] = STATE_UNAVAILABLE
        out["message"] = ua_missing_message()
        if not _ua_warned[0]:
            _ua_warned[0] = True
        return out

    try:
        table = ticker_cik_map(force_refresh=force_refresh)
        if not table:
            # The SEC refused or could not be reached. This is NOT evidence
            # about the ticker, so it must not read as "not covered".
            out["state"] = STATE_UNAVAILABLE
            out["message"] = ("Could not read the SEC ticker list "
                              "(SEC unreachable or rate-limited)")
            return out

        sym = str(ticker).upper().strip()
        raw_cik = table.get(sym)
        if not raw_cik:
            # The table was read and this ticker genuinely is not in it: a
            # foreign private issuer, an ETF, or a name that does not file.
            out["state"] = STATE_NOT_COVERED
            out["message"] = ("Not in the SEC ticker list, so no Form 4 "
                              "filings (foreign private issuer, fund, or "
                              "non-filer)")
            return out
        cik = str(int(raw_cik)) if str(raw_cik).isdigit() else raw_cik

        index = form4_index(ticker, cik=cik, force_refresh=force_refresh)
        if index is None:
            out["state"] = STATE_UNAVAILABLE
            out["message"] = "Could not read the SEC filing list"
            return out
        if not index:
            out["state"] = STATE_NO_ACTIVITY
            out["message"] = "Company files with the SEC, but has no Form 4 filings"
            return out

        # Only filings whose period could fall inside the window, plus a
        # margin: Form 4 is due within two business days, and an amendment
        # can arrive much later than the trade it corrects.
        cutoff = (_as_date(datetime.now(timezone.utc)) or date.today()) - timedelta(
            days=int(lookback_days) + 30)
        wanted = [f for f in index
                  if (_as_date(f.get("filing_date")) or date.max) >= cutoff]
        wanted = wanted[:int(max_filings or MAX_FILINGS_PER_TICKER)]

        docs = []
        for f in wanted:
            xml = form4_document(cik, f["accession"], f["document"],
                                 force_refresh=force_refresh)
            if not xml:
                out["errors"].append({"accession": f["accession"],
                                      "error": "document not retrieved"})
                continue
            docs.append({"xml": xml, "accession": f["accession"],
                         "filed_at": f["filed_at"],
                         "ticker": str(ticker).upper()})
            if save_documents is not None:
                save_documents.append({"accession": f["accession"],
                                       "document": f["document"],
                                       "form": f["form"],
                                       "filed_at": f["filed_at"],
                                       "xml": xml})

        if not docs:
            out["state"] = STATE_UNAVAILABLE
            out["message"] = "SEC filing list read, but no filing could be retrieved"
            return out

        parsed = parse_many(docs)
        out["records"] = parsed["records"]
        out["errors"].extend(parsed["errors"])
        for meta in parsed["metas"]:
            for name in meta.get("plan_flag_elements") or []:
                if name not in out["plan_flag_elements"]:
                    out["plan_flag_elements"].append(name)

        try:
            save_records(ticker, parsed["records"])
        except Exception as e:
            out["errors"].append({"accession": None,
                                  "error": f"cache write failed: {e}"})
        return out

    except SecUnavailable as e:
        out["state"] = STATE_UNAVAILABLE
        out["message"] = f"SEC unavailable: {e}"
        return out
    except Exception as e:
        out["state"] = STATE_UNAVAILABLE
        out["message"] = f"SEC path failed: {type(e).__name__}: {e}"
        return out
    finally:
        out["requests"] = request_count() - started_at


def activity_for_ticker(ticker: str,
                        as_of=None,
                        lookback_days: int = 180,
                        use_cache_only: bool = False,
                        force_refresh: bool = False,
                        **thresholds) -> dict:
    """Fetch (or read the cache) and aggregate, in one call. Never raises."""
    if use_cache_only:
        records = load_records(ticker)
        cov = coverage_state(ticker)
        if cov:
            return insider_activity([], as_of=as_of, lookback_days=lookback_days,
                                    state=STATE_NOT_COVERED,
                                    message=cov["message"], ticker=ticker,
                                    **thresholds)
        state = STATE_COMPUTED if records else STATE_UNAVAILABLE
        message = None if records else "No cached SEC records for this ticker"
        return insider_activity(records, as_of=as_of,
                                lookback_days=lookback_days, state=state,
                                message=message, ticker=ticker, **thresholds)

    fetched = fetch_records(ticker, lookback_days=lookback_days,
                            force_refresh=force_refresh)
    summary = insider_activity(fetched["records"], as_of=as_of,
                               lookback_days=lookback_days,
                               state=fetched["state"],
                               message=fetched["message"],
                               ticker=str(ticker).upper(), **thresholds)
    summary["requests"] = fetched["requests"]
    summary["plan_flag_elements"] = fetched["plan_flag_elements"]
    if fetched["errors"]:
        summary["errors"] = fetched["errors"]
    return summary


# ═══════════════════════════════════════════════════════════════════════════
# REPORTING  (shared by se.py's report section and the --insider CLI)
# ═══════════════════════════════════════════════════════════════════════════

def fmt_usd(v) -> str:
    if v is None:
        return "n/a"
    v = float(v)
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e9:
        return f"{sign}${a/1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a/1e6:.2f}M"
    if a >= 1e3:
        return f"{sign}${a/1e3:.1f}K"
    return f"{sign}${a:,.0f}"


def fmt_shares(v) -> str:
    if v is None:
        return "n/a"
    return f"{float(v):,.0f}"


ROLE_LABEL = {
    ROLE_CEO_CFO: "CEO/CFO",
    ROLE_OFFICER: "other officer",
    ROLE_DIRECTOR: "director",
    ROLE_TEN_PCT: "10% owner",
    ROLE_OTHER: "other",
}


def describe_side(side: Optional[dict], label: str, indent: str = "  ") -> list:
    """Plain-text lines for one side of the summary. No colour: se.py wraps
    these with its own colour helpers."""
    if not side or not side.get("transactions"):
        below = (side or {}).get("below_threshold") or {}
        if below.get("transactions"):
            return [f"{indent}{label}: none above the threshold "
                    f"({below['transactions']} smaller, "
                    f"{fmt_usd(below.get('usd_total'))})"]
        return [f"{indent}{label}: none"]

    lines = []
    bits = [f"{side['transactions']} transaction" + ("s" if side["transactions"] != 1 else ""),
            f"{side['distinct_insiders']} insider" + ("s" if side["distinct_insiders"] != 1 else "")]
    total = f"{fmt_usd(side.get('usd_total'))}"
    if side.get("usd_unknown"):
        total += f" ({side['usd_unknown']} with no price on the filing)"
    lines.append(f"{indent}{label}: {', '.join(bits)}, {total}")

    roles = side.get("by_role_insiders") or {}
    if roles:
        parts = [f"{ROLE_LABEL.get(k, k)} {v}" for k, v in roles.items()]
        lines.append(f"{indent}  by role: {', '.join(parts)}")

    big = side.get("largest")
    if big:
        who = big.get("insider_name") or "unknown"
        role = ROLE_LABEL.get(big.get("role"), big.get("role") or "")
        tail = ""
        if big.get("holdings_change_pct") is not None:
            tail = f", {big['holdings_change_pct']*100:+.1f}% of their holding"
        lines.append(f"{indent}  largest: {who} ({role}) "
                     f"{fmt_usd(big.get('usd'))} on {big.get('transaction_date')}{tail}")

    below = side.get("below_threshold") or {}
    if below.get("transactions"):
        lines.append(f"{indent}  plus {below['transactions']} below the threshold "
                     f"({fmt_usd(below.get('usd_total'))}), listed but not counted")
    return lines


def describe(summary: dict) -> list:
    """The whole INSIDER ACTIVITY section as plain-text lines."""
    if not summary:
        return ["  No insider data."]

    state = summary.get("state")
    src = summary.get("source")
    src_label = {
        SOURCE_SEC: "SEC Form 4 (open-market transactions only)",
        SOURCE_YAHOO: "Yahoo summary (all transaction types, not just open-market)",
    }.get(src, src or "unknown")

    lines = [f"  Source: {src_label}"]
    if summary.get("window_start") and summary.get("window_end"):
        lines.append(f"  Window: {summary['window_start']} to {summary['window_end']}"
                     f"  ({summary.get('lookback_days')} days)")

    if state == STATE_NOT_COVERED:
        lines.append(f"  {summary.get('message') or 'Not covered by Form 4 (US filings only)'}")
        return lines
    if state == STATE_UNAVAILABLE:
        lines.append(f"  {summary.get('message') or 'Insider filings unavailable'}")
        return lines
    if state == STATE_NO_ACTIVITY:
        lines.append(f"  {summary.get('message') or 'No open-market purchases or sales in the window'}")
        if summary.get("excluded_total"):
            lines.append(f"  Excluded (not open-market): {_excluded_text(summary)}")
        return lines

    lines += describe_side(summary.get("purchases"), "Purchases")
    lines += describe_side(summary.get("sales_discretionary"), "Sales, discretionary")
    lines += describe_side(summary.get("sales_planned"), "Sales, 10b5-1 plan")
    lines += describe_side(summary.get("sales_exercise_related"), "Sales, exercise-related")

    if summary.get("excluded_total"):
        lines.append(f"  Excluded (not open-market): {_excluded_text(summary)}")

    cb = summary.get("cluster_buying_detail") or {}
    if summary.get("cluster_buying"):
        lines.append(f"  Cluster buying: {cb.get('buyers')} insiders bought between "
                     f"{cb.get('window_start')} and {cb.get('window_end')} "
                     f"({fmt_usd(cb.get('usd'))})")
    else:
        th = (summary.get("thresholds") or {})
        lines.append(f"  Cluster buying: no ({cb.get('buyers', 0)} insiders in the "
                     f"tightest window; needs {th.get('cluster_min_buyers')} "
                     f"within {th.get('cluster_window_days')} days)")
    if summary.get("cluster_selling"):
        cs = summary.get("cluster_selling_detail") or {}
        lines.append(f"  Cluster selling: {cs.get('buyers')} insiders sold "
                     f"{fmt_usd(cs.get('usd'))} between {cs.get('window_start')} "
                     f"and {cs.get('window_end')}")

    lines.append("  Note: insider data is noisy. Open-market purchases carry the")
    lines.append("  signal; sales happen for taxes, diversification and plans.")
    return lines


def _excluded_text(summary) -> str:
    parts = []
    for code, n in (summary.get("excluded") or {}).items():
        base = code.split(" ")[0]
        meaning = EXCLUDED_CODE_MEANING.get(base)
        label = f"{code} ({meaning})" if meaning and "(derivative)" not in code else code
        parts.append(f"{n}x {label}")
    return ", ".join(parts) or "none"


# ═══════════════════════════════════════════════════════════════════════════
# CLI:  python insider_filings.py TICKER [--days N] [--as-of YYYY-MM-DD]
# ═══════════════════════════════════════════════════════════════════════════

def transaction_table(records: Iterable[dict], as_of=None,
                      lookback_days: int = 180) -> list:
    """Row-per-transaction table for eyeballing against EDGAR."""
    win_start, win_end = _window_bounds(as_of, lookback_days)
    rows = []
    for r in records:
        d = _as_date(r.get("transaction_date"))
        if d is None or not (win_start <= d <= win_end):
            continue
        rows.append(r)
    rows.sort(key=lambda r: (r.get("transaction_date") or "", r.get("insider_name") or ""))
    return rows


def print_table(rows: list) -> None:
    head = (f"{'date':<11} {'insider':<26} {'role':<14} {'cd':<3} "
            f"{'shares':>11} {'price':>9} {'usd':>12}  flags")
    print(head)
    print("-" * len(head))
    for r in rows:
        flags = []
        if r.get("exercise_related"):
            flags.append("exercise")
        if r.get("plan_flag") == PLAN_PLANNED:
            flags.append("10b5-1")
        elif r.get("plan_flag") == PLAN_UNKNOWN:
            flags.append("plan?")
        if r.get("ownership") == "I":
            flags.append("indirect")
        if r.get("superseded_by"):
            flags.append("amended")
        if (r.get("document_type") or "").endswith("/A"):
            flags.append("is-amendment")
        if r.get("table") == "derivative":
            flags.append("derivative")
        price = f"{r['price']:,.2f}" if r.get("price") is not None else "-"
        usd = fmt_usd(r["usd"]) if r.get("usd") is not None else "-"
        print(f"{(r.get('transaction_date') or '-'):<11} "
              f"{(r.get('insider_name') or '-')[:26]:<26} "
              f"{ROLE_LABEL.get(r.get('role'), '-')[:14]:<14} "
              f"{(r.get('code') or '-'):<3} "
              f"{fmt_shares(r.get('shares')):>11} {price:>9} {usd:>12}  "
              f"{','.join(flags)}")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip().splitlines()[0])
        print("\nusage: python insider_filings.py TICKER [--days N] "
              "[--as-of YYYY-MM-DD] [--cached] [--json]\n"
              "                                       "
              "[--save-fixtures DIR]")
        return 0

    ticker = argv[0].upper()
    days = 180
    as_of = None
    cached = "--cached" in argv
    as_json = "--json" in argv
    if "--days" in argv:
        try:
            days = int(argv[argv.index("--days") + 1])
        except (IndexError, ValueError):
            print("--days needs a number"); return 2
    if "--as-of" in argv:
        try:
            as_of = _as_date(argv[argv.index("--as-of") + 1])
        except IndexError:
            print("--as-of needs a date"); return 2

    if not cached and not user_agent():
        print(ua_missing_message())
        print("\n(or pass --cached to read records already on disk)")
        return 2

    save_dir = None
    if "--save-fixtures" in argv:
        try:
            save_dir = Path(argv[argv.index("--save-fixtures") + 1])
        except IndexError:
            print("--save-fixtures needs a directory"); return 2

    raw_docs: list = [] if save_dir else None
    if cached:
        recs = load_records(ticker)
        fetched = {"requests": 0, "plan_flag_elements": [], "errors": []}
    else:
        fetched = fetch_records(ticker, lookback_days=days,
                                save_documents=raw_docs)
        recs = fetched["records"]

    summary = insider_activity(
        recs, as_of=as_of, lookback_days=days,
        min_purchase_usd=10_000, cluster_min_buyers=3, cluster_window_days=30,
        sell_cluster_min=3, sell_cluster_min_usd=1_000_000,
        state=fetched.get("state", STATE_COMPUTED) if not cached else (
            STATE_COMPUTED if recs else STATE_UNAVAILABLE),
        message=fetched.get("message") if not cached else (
            None if recs else "No cached SEC records for this ticker"),
        ticker=ticker)

    if as_json:
        print(json.dumps(summary, indent=1, default=str))
        return 0

    print(f"\n  INSIDER ACTIVITY  {ticker}   (last {days} days)")
    print()
    rows = transaction_table(recs, as_of=as_of, lookback_days=days)
    if rows:
        print_table(rows)
        print()
    for line in describe(summary):
        print(line)

    # Always reported, present or absent: this is the one element name the
    # parser must not assume, so "none found" is itself the finding.
    if not cached:
        els = fetched.get("plan_flag_elements") or []
        n = len({r.get("filing_accession") for r in recs})
        if els:
            print(f"\n  10b5-1 element(s) found in {n} filing(s): "
                  f"{', '.join(els)}")
        else:
            print(f"\n  10b5-1 element: NONE found in {n} filing(s). Either "
                  f"they all predate\n  2023-04-01, or the element is named "
                  f"something the pattern /10b5/ misses.")
        planned = sum(1 for r in recs if r.get("plan_flag") == PLAN_PLANNED)
        unknown = sum(1 for r in recs if r.get("plan_flag") == PLAN_UNKNOWN)
        print(f"  plan flags: {planned} planned, {unknown} plan_unknown, "
              f"{len(recs) - planned - unknown} not_planned")

    if save_dir and raw_docs:
        save_dir.mkdir(parents=True, exist_ok=True)
        for d in raw_docs:
            name = (f"real_{ticker}_{d['form'].replace('/', 'A')}_"
                    f"{d['accession']}.xml")
            (save_dir / name).write_text(d["xml"], "utf-8")
        print(f"  saved {len(raw_docs)} raw filing(s) to {save_dir}")

    if fetched.get("requests"):
        print(f"  SEC requests this run: {fetched['requests']}")
    if fetched.get("errors"):
        print(f"  {len(fetched['errors'])} filing(s) could not be read")
    print()
    return 0


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(main())

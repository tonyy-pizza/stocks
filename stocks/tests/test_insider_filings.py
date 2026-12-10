#!/usr/bin/env python3
"""Offline tests for insider_filings.py. No network, no yfinance.

Plain asserts and a tiny runner, matching market_data.py's own _self_test_*
style rather than adding a pytest dependency to the pipeline.

    python test_insider_filings.py          # all
    python test_insider_filings.py -v       # list each test

Covers items 1-11 of the v5.6 handoff's test list. Items 12-16 are
integration tests against se.py and live in the evaluator's own tests,
because they need score_candidate() and the batch JSON writer.
"""
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import insider_filings as ins   # noqa: E402

FIX = HERE / "fixtures" / "insider"

#: Thresholds the handoff proposes. Tests state them explicitly rather than
#: importing se.py, so a tuning change there cannot silently rewrite what
#: these tests assert.
MIN_PURCHASE_USD = 10_000
CLUSTER_MIN_BUYERS = 3
CLUSTER_WINDOW_DAYS = 30
SELL_CLUSTER_MIN = 3
SELL_CLUSTER_MIN_USD = 1_000_000

AS_OF = date(2026, 12, 1)


def load(name, accession=None, filed_at=None, ticker="AAPL"):
    """Parse one fixture. filed_at defaults to the day after the period, which
    is inside Form 4's two-business-day deadline."""
    text = (FIX / name).read_text("utf-8")
    out = ins.parse_report(text, ticker=ticker,
                           accession=accession or name.replace(".xml", ""),
                           filed_at=filed_at)
    if filed_at is None:
        period = out["meta"].get("period_of_report")
        if period:
            filed = (date.fromisoformat(period) + timedelta(days=1)).isoformat()
            out = ins.parse_report(text, ticker=ticker,
                                   accession=accession or name.replace(".xml", ""),
                                   filed_at=f"{filed}T22:30:00.000Z")
    return out


def records(*names):
    rows = []
    for n in names:
        rows.extend(load(n)["records"])
    ins.link_exercises(rows)
    ins.link_amendments(rows)
    return rows


def summarize(rows, as_of=AS_OF, lookback_days=365, **kw):
    opts = dict(min_purchase_usd=MIN_PURCHASE_USD,
                cluster_min_buyers=CLUSTER_MIN_BUYERS,
                cluster_window_days=CLUSTER_WINDOW_DAYS,
                sell_cluster_min=SELL_CLUSTER_MIN,
                sell_cluster_min_usd=SELL_CLUSTER_MIN_USD)
    opts.update(kw)
    return ins.insider_activity(rows, as_of=as_of,
                                lookback_days=lookback_days, **opts)


# ── 1. transaction codes ───────────────────────────────────────────────────

def test_open_market_purchase_counted():
    s = summarize(records("buy_open_market.xml"))
    assert s["state"] == "computed", s["state"]
    assert s["purchases"]["transactions"] == 1
    assert s["purchases"]["usd_total"] == 225_500.0
    assert s["excluded_total"] == 0


def test_open_market_sale_counted():
    s = summarize(records("sell_discretionary.xml"))
    assert s["sales_discretionary"]["transactions"] == 1
    assert s["sales_discretionary"]["usd_total"] == 920_000.0
    assert s["purchases"]["transactions"] == 0


def test_award_exercise_tax_gift_disposition_all_excluded():
    for name, code in (("award.xml", "A"), ("tax_withholding.xml", "F"),
                       ("gift.xml", "G"), ("disposition_to_issuer.xml", "D")):
        s = summarize(records(name))
        assert s["purchases"]["transactions"] == 0, (name, "counted as a buy")
        assert s["sales_discretionary"]["transactions"] == 0, (name, "counted as a sale")
        assert s["excluded_total"] == 1, (name, s["excluded"])
        assert code in s["excluded"], (name, s["excluded"])
    # M is excluded too, and appears on both tables of a real exercise
    s = summarize(records("exercise_and_sale.xml"))
    assert "M" in s["excluded"], s["excluded"]
    assert "M (derivative)" in s["excluded"], s["excluded"]


def test_derivative_rows_never_count_as_purchases():
    s = summarize(records("derivative_only_buy.xml"))
    assert s["purchases"]["transactions"] == 0, "derivative P counted as open-market"
    assert s["excluded"].get("P (derivative)") == 1, s["excluded"]


# ── 2. USD ─────────────────────────────────────────────────────────────────

def test_usd_is_shares_times_price():
    r = load("buy_open_market.xml")["records"][0]
    assert r["shares"] == 1000 and r["price"] == 225.5
    assert r["usd"] == 225_500.0


def test_missing_price_gives_none_not_zero():
    r = load("buy_no_price.xml")["records"][0]
    assert r["price"] is None, r["price"]
    assert r["usd"] is None, r["usd"]


def test_zero_price_gives_none_not_zero():
    r = load("buy_zero_price.xml")["records"][0]
    assert r["price"] == 0.0
    assert r["usd"] is None, "a zero price must not become usd=0"


def test_unknown_usd_is_reported_not_hidden():
    s = summarize(records("buy_open_market.xml", "buy_no_price.xml",
                          "buy_zero_price.xml"))
    assert s["purchases"]["transactions"] == 3
    assert s["purchases"]["usd_unknown"] == 2, s["purchases"]
    # the known total is intact: the unknowns did not drag it to zero
    assert s["purchases"]["usd_total"] == 225_500.0


# ── 3. distinct insiders keyed on CIK ──────────────────────────────────────

def test_distinct_insiders_keyed_on_cik_not_name():
    base = (FIX / "buy_open_market.xml").read_text("utf-8")
    # same CIK, name spelled two ways -> ONE insider
    other = base.replace("COOK TIMOTHY D", "Cook Timothy Donald")
    rows = []
    for i, text in enumerate((base, other)):
        rows.extend(ins.parse_report(text, accession=f"acc-{i}",
                                     filed_at="2026-11-04T22:30:00Z")["records"])
    s = summarize(rows)
    assert s["purchases"]["transactions"] == 2
    assert s["purchases"]["distinct_insiders"] == 1, "name spelling split one person"

    # different CIK, same name -> TWO insiders
    twin = base.replace("0001214128", "0009999999")
    rows = ins.parse_report(base, accession="a", filed_at="2026-11-04T22:30:00Z")["records"]
    rows += ins.parse_report(twin, accession="b", filed_at="2026-11-04T22:30:00Z")["records"]
    s = summarize(rows)
    assert s["purchases"]["distinct_insiders"] == 2, "two CIKs merged into one"


# ── 4. multi-owner filing ──────────────────────────────────────────────────

def test_multi_owner_counts_transaction_once_and_owners_separately():
    out = load("multi_owner.xml")
    assert len(out["meta"]["owners"]) == 2, out["meta"]["owners"]
    assert len(out["records"]) == 1, "one transaction became several records"
    s = summarize(out["records"])
    assert s["purchases"]["transactions"] == 1, "transaction double counted"
    assert s["purchases"]["distinct_insiders"] == 2, "owners not counted separately"
    assert s["purchases"]["usd_total"] == 315_000.0


# ── 5. amendments ──────────────────────────────────────────────────────────

def test_amendment_replaces_original_in_summary_but_cache_keeps_both():
    rows = records("amend_original.xml", "amend_amendment.xml")
    assert len(rows) == 2, "cache must keep both the original and the amendment"
    orig = [r for r in rows if r["document_type"] == "4"][0]
    amend = [r for r in rows if r["document_type"] == "4/A"][0]
    assert orig["superseded_by"] == amend["filing_accession"], orig["superseded_by"]
    assert amend["amends"] == orig["filing_accession"], amend["amends"]

    s = summarize(rows)
    assert s["purchases"]["transactions"] == 1, "amendment added to the original"
    # 500 shares at 205, not the original's 9999
    assert s["purchases"]["usd_total"] == 102_500.0, s["purchases"]["usd_total"]


def test_before_the_amendment_is_filed_the_original_still_counts():
    """Point-in-time: an amendment cannot retroactively rewrite the past."""
    rows = records("amend_original.xml", "amend_amendment.xml")
    for r in rows:
        if r["document_type"] == "4/A":
            r["filed_at"] = "2026-09-01T22:30:00+00:00"
    s = summarize(rows, as_of=date(2026, 8, 1))
    assert s["purchases"]["transactions"] == 1
    assert s["purchases"]["usd_total"] == 9999 * 205.0, s["purchases"]["usd_total"]


# ── 6. exercise-related sales ──────────────────────────────────────────────

def test_same_day_exercise_and_sale_is_exercise_related():
    rows = records("exercise_and_sale.xml")
    s = summarize(rows)
    assert s["sales_exercise_related"]["transactions"] == 1, s["sales_exercise_related"]
    assert s["sales_discretionary"]["transactions"] == 0, "cashless exercise read as discretionary"
    assert s["sales_planned"]["transactions"] == 0


def test_sale_without_a_same_day_exercise_stays_discretionary():
    rows = records("sell_discretionary.xml")
    s = summarize(rows)
    assert s["sales_discretionary"]["transactions"] == 1
    assert s["sales_exercise_related"]["transactions"] == 0


# ── 7. 10b5-1 plan flag ────────────────────────────────────────────────────

def test_post_2023_plan_flag_is_read():
    planned = load("sell_planned_10b51.xml")["records"][0]
    assert planned["plan_flag"] == "planned", planned["plan_flag"]
    assert planned["plan_flag_element"] is not None, "flag element not located"

    not_planned = load("sell_discretionary.xml")["records"][0]
    assert not_planned["plan_flag"] == "not_planned", not_planned["plan_flag"]


def test_pre_2023_filing_is_plan_unknown():
    r = load("sell_pre2023.xml")["records"][0]
    assert r["plan_flag"] == "plan_unknown", r["plan_flag"]
    assert r["plan_flag_element"] is None


def test_planned_sales_are_split_out_of_discretionary():
    s = summarize(records("sell_discretionary.xml", "sell_planned_10b51.xml"))
    assert s["sales_planned"]["transactions"] == 1, s["sales_planned"]
    assert s["sales_discretionary"]["transactions"] == 1, s["sales_discretionary"]


def test_plan_flag_element_name_is_discovered_not_assumed():
    """The parser must find the flag whatever the element is called."""
    base = (FIX / "sell_planned_10b51.xml").read_text("utf-8")
    renamed = base.replace("aff10b5One", "rule10b5OneIndicator")
    r = ins.parse_report(renamed, accession="x",
                         filed_at="2026-10-16T22:30:00Z")["records"][0]
    assert r["plan_flag"] == "planned", "flag missed under a different element name"
    assert r["plan_flag_element"] == "rule10b5OneIndicator", r["plan_flag_element"]


# ── 8. cluster rule boundaries ─────────────────────────────────────────────

def _buy(cik, day, usd=50_000, shares=100):
    return {"ticker": "T", "cik": "1", "filing_accession": f"{cik}-{day}",
            "filed_at": f"{day}T12:00:00+00:00", "transaction_date": day,
            "insider_cik": cik, "insider_name": f"owner {cik}",
            "is_officer": False, "officer_title": None, "is_director": True,
            "is_ten_pct_owner": False, "role": "director", "code": "P",
            "shares": shares, "price": usd / shares, "usd": usd,
            "ownership": "D", "post_holdings": None, "plan_flag": "not_planned",
            "plan_flag_element": None, "exercise_related": False, "amends": None,
            "superseded_by": None, "table": "non_derivative",
            "acquired_disposed": "A", "document_type": "4",
            "period_of_report": day, "insider_ciks": [cik],
            "insider_names": [f"owner {cik}"], "n_owners": 1,
            "security_title": "Common Stock"}


def test_cluster_exactly_three_buyers_in_thirty_days():
    rows = [_buy("1", "2026-11-01"), _buy("2", "2026-11-15"),
            _buy("3", "2026-12-01")]
    s = summarize(rows)
    assert s["cluster_buying"] is True, s["cluster_buying_detail"]


def test_three_buyers_spread_over_thirty_one_days_is_not_a_cluster():
    rows = [_buy("1", "2026-11-01"), _buy("2", "2026-11-15"),
            _buy("3", "2026-12-02")]
    s = summarize(rows)
    assert s["cluster_buying"] is False, s["cluster_buying_detail"]


def test_one_person_buying_three_times_is_not_a_cluster():
    rows = [_buy("1", "2026-11-01"), _buy("1", "2026-11-10"),
            _buy("1", "2026-11-20")]
    s = summarize(rows)
    assert s["cluster_buying"] is False, "repeat buys by one person read as a cluster"
    assert s["purchases"]["transactions"] == 3
    assert s["purchases"]["distinct_insiders"] == 1


def test_two_buyers_is_not_a_cluster():
    rows = [_buy("1", "2026-11-01"), _buy("2", "2026-11-02")]
    assert summarize(rows)["cluster_buying"] is False


def test_sell_cluster_needs_both_the_headcount_and_the_dollars():
    def sell(cik, day, usd):
        r = _buy(cik, day, usd=usd)
        r["code"] = "S"
        r["acquired_disposed"] = "D"
        return r
    # three sellers, but only $300k: below SELL_CLUSTER_MIN_USD
    small = [sell("1", "2026-11-01", 100_000), sell("2", "2026-11-05", 100_000),
             sell("3", "2026-11-09", 100_000)]
    assert summarize(small)["cluster_selling"] is False

    big = [sell("1", "2026-11-01", 500_000), sell("2", "2026-11-05", 500_000),
           sell("3", "2026-11-09", 500_000)]
    assert summarize(big)["cluster_selling"] is True

    # $3m but only two people: not a cluster
    two = [sell("1", "2026-11-01", 1_500_000), sell("2", "2026-11-05", 1_500_000)]
    assert summarize(two)["cluster_selling"] is False


# ── 9. minimum purchase size ───────────────────────────────────────────────

def test_small_purchase_is_listed_but_not_counted_toward_the_verdict():
    s = summarize(records("buy_small_director.xml"))
    assert s["purchases"]["transactions"] == 0, "a $2,000 buy counted toward the verdict"
    assert s["purchases"]["below_threshold"]["transactions"] == 1, s["purchases"]
    assert s["purchases"]["below_threshold"]["usd_total"] == 2_000.0
    # and it cannot manufacture a cluster
    assert s["cluster_buying"] is False


def test_small_purchases_cannot_build_a_cluster():
    rows = [_buy("1", "2026-11-01", usd=2_000), _buy("2", "2026-11-05", usd=2_000),
            _buy("3", "2026-11-09", usd=2_000)]
    s = summarize(rows)
    assert s["cluster_buying"] is False, "token buys manufactured a cluster"


# ── 10. point-in-time ──────────────────────────────────────────────────────

def test_filing_is_invisible_before_its_acceptance_time():
    """Transaction date inside the window, filed after as_of -> invisible."""
    rows = load("buy_open_market.xml",
                filed_at="2026-11-20T22:30:00.000Z")["records"]
    assert rows[0]["transaction_date"] == "2026-11-03"

    visible = summarize(rows, as_of=date(2026, 12, 1))
    assert visible["purchases"]["transactions"] == 1

    hidden = summarize(rows, as_of=date(2026, 11, 10))
    assert hidden["purchases"]["transactions"] == 0, \
        "a filing was visible before it was filed"
    assert hidden["state"] == "no_activity", hidden["state"]


def test_transaction_outside_the_lookback_window_is_excluded():
    rows = load("sell_pre2023.xml")["records"]
    s = summarize(rows, as_of=date(2026, 12, 1), lookback_days=180)
    assert s["transactions_considered"] == 0, "a 2022 trade counted in a 180-day window"
    assert s["state"] == "no_activity"


# ── 11. states ─────────────────────────────────────────────────────────────

def test_canadian_ticker_is_not_covered():
    cov = ins.coverage_state("DOL.TO")
    assert cov is not None and cov["state"] == "not_covered", cov
    assert "Not covered by Form 4" in cov["message"], cov["message"]
    assert "Toronto" in cov["message"], cov["message"]
    for t in ("SHOP.TO", "ABC.V", "XYZ.CN", "QRS.NE"):
        assert ins.coverage_state(t)["state"] == "not_covered", t
    assert ins.coverage_state("AAPL") is None
    assert ins.coverage_state("BRK-B") is None


def test_not_covered_summary_says_so_and_does_not_claim_no_activity():
    cov = ins.coverage_state("DOL.TO")
    s = summarize([], **{}) if False else ins.insider_activity(
        [], as_of=AS_OF, lookback_days=180, state="not_covered",
        message=cov["message"], ticker="DOL.TO")
    assert s["state"] == "not_covered"
    assert s["purchases"] is None, "not_covered invented purchase figures"
    assert "Not covered by Form 4" in s["message"]


def test_covered_ticker_with_no_qualifying_rows_is_no_activity():
    s = summarize(records("award.xml"))   # only an award in the window
    assert s["state"] == "no_activity", s["state"]
    assert "No open-market purchases or sales" in s["message"], s["message"]
    assert s["excluded_total"] == 1, "the award vanished instead of being excluded"


def test_missing_user_agent_is_unavailable_and_does_not_raise(monkeypatch=None):
    import os
    saved = os.environ.pop("SEC_USER_AGENT", None)
    try:
        assert ins.user_agent() is None
        out = ins.fetch_records("AAPL")
        assert out["state"] == "unavailable", out["state"]
        assert "SEC_USER_AGENT" in out["message"], out["message"]
        assert out["requests"] == 0, "it went to the network without a User-Agent"
    finally:
        if saved is not None:
            os.environ["SEC_USER_AGENT"] = saved


def test_blocked_sec_is_unavailable_not_not_covered():
    """The distinction the whole change is for: a refused request is not
    evidence that a company has no insiders."""
    import os
    saved_ua = os.environ.get("SEC_USER_AGENT")
    os.environ["SEC_USER_AGENT"] = "test-agent (offline test)"
    saved_get = ins._sec_get
    saved_cached = ins._cached
    try:
        def refuse(*a, **k):
            raise ins.SecUnavailable("403 Request Rate Threshold Exceeded")
        ins._sec_get = refuse
        # bypass market_data's cache so a previous real fetch cannot mask this
        ins._cached = lambda key, fetch, ttl, force_refresh=False: (
            None if _swallow(fetch) else None)

        out = ins.fetch_records("AAPL")
        assert out["state"] == "unavailable", \
            f"a blocked SEC read as {out['state']!r}"
        assert "unreachable" in out["message"] or "rate" in out["message"].lower(), \
            out["message"]

        s = ins.insider_activity([], state=out["state"], message=out["message"],
                                 source=ins.SOURCE_SEC, as_of=AS_OF)
        assert s["purchases"] is None, "invented figures for a blocked request"
        text = "\n".join(ins.describe(s))
        assert "No open-market purchases" not in text, \
            "a blocked request claimed there was no activity"
        assert "Not covered" not in text, \
            "a blocked request claimed the company does not file"
    finally:
        ins._sec_get = saved_get
        ins._cached = saved_cached
        if saved_ua is None:
            os.environ.pop("SEC_USER_AGENT", None)
        else:
            os.environ["SEC_USER_AGENT"] = saved_ua


def _swallow(fetch):
    try:
        fetch()
    except Exception:
        pass
    return False


def test_ticker_absent_from_a_readable_map_is_not_covered():
    """A map we DID read, that simply lacks the ticker, is `not_covered`."""
    saved = ins._cached
    try:
        ins._cached = lambda key, fetch, ttl, force_refresh=False: (
            {"AAPL": "320193"} if key == "sec_ticker_cik_map" else None)
        import os
        os.environ["SEC_USER_AGENT"] = "test-agent (offline test)"
        out = ins.fetch_records("NOSUCHTICKER")
        assert out["state"] == "not_covered", out["state"]
        assert "no Form 4" in out["message"], out["message"]
    finally:
        ins._cached = saved
        os.environ.pop("SEC_USER_AGENT", None)


def test_parse_failure_does_not_raise():
    out = load("broken_truncated.xml")
    assert out["records"] == []
    assert out["meta"]["error"], "a truncated filing parsed clean"
    s = summarize(out["records"])
    assert s["state"] == "no_activity"


def test_empty_and_garbage_input_do_not_raise():
    for bad in ("", "   ", None, "not xml at all", "<html><body>429</body></html>"):
        out = ins.parse_report(bad, accession="x")
        assert out["records"] == [], bad
    assert ins.insider_activity(None, as_of=AS_OF)["state"] == "no_activity"
    assert ins.insider_activity([{}], as_of=AS_OF)["state"] == "no_activity"


def test_unavailable_state_carries_no_invented_figures():
    s = ins.insider_activity([], as_of=AS_OF, state="unavailable",
                             message="SEC unreachable", source="yahoo_summary")
    assert s["purchases"] is None and s["sales_discretionary"] is None
    assert s["cluster_buying"] is False
    assert s["source"] == "yahoo_summary"


# ── extras: roles, ownership, cache ────────────────────────────────────────

def test_role_classification():
    assert ins.classify_role(True, False, False, "Chief Executive Officer") == "ceo_cfo"
    assert ins.classify_role(True, True, False, "President and CEO") == "ceo_cfo"
    assert ins.classify_role(True, False, False, "CFO") == "ceo_cfo"
    assert ins.classify_role(True, False, False, "Chief Financial Officer") == "ceo_cfo"
    assert ins.classify_role(True, False, False, "Principal Financial Officer") == "ceo_cfo"
    assert ins.classify_role(True, False, False,
                             "Senior Vice President, General Counsel") == "other_officer"
    assert ins.classify_role(False, True, False, None) == "director"
    assert ins.classify_role(False, False, True, None) == "ten_pct_owner"
    assert ins.classify_role(False, False, False, None) == "other"
    # a CEO who is also a director is a CEO, not a director
    assert ins.classify_role(True, True, False, "Chief Executive Officer") == "ceo_cfo"


def test_role_counts_in_summary():
    s = summarize(records("buy_open_market.xml", "multi_owner.xml"))
    assert s["purchases"]["by_role"].get("ceo_cfo") == 1, s["purchases"]["by_role"]
    assert s["purchases"]["by_role"].get("director") == 1, s["purchases"]["by_role"]


def test_largest_purchase_reports_role_and_holdings_change():
    s = summarize(records("buy_open_market.xml", "multi_owner.xml"))
    big = s["purchases"]["largest"]
    assert big["usd"] == 315_000.0, big
    assert big["role"] == "director"
    # 1500 new shares on top of 20000 held before
    assert abs(big["holdings_change_pct"] - (1500 / 20000)) < 1e-9, big


def test_holdings_change_is_signed_so_a_sale_reads_as_a_reduction():
    s = summarize(records("sell_discretionary.xml"))
    big = s["sales_discretionary"]["largest"]
    assert big["holdings_change_pct"] is not None
    assert big["holdings_change_pct"] < 0, \
        f"a sale reported as a holdings increase: {big['holdings_change_pct']}"
    # 4000 sold out of 60000 held beforehand
    assert abs(big["holdings_change_pct"] + (4000 / 60000)) < 1e-9, big

    b = summarize(records("buy_open_market.xml"))["purchases"]["largest"]
    assert b["holdings_change_pct"] > 0, "a purchase reported as a reduction"


def test_indirect_ownership_is_kept_and_included():
    r = load("buy_indirect.xml")["records"][0]
    assert r["ownership"] == "I", r["ownership"]
    s = summarize([r])
    assert s["purchases"]["transactions"] == 1, "indirect holding dropped"


def test_summary_is_json_serializable():
    s = summarize(records("buy_open_market.xml", "exercise_and_sale.xml",
                          "multi_owner.xml", "award.xml"))
    json.dumps(s)   # must not raise


def test_record_cache_round_trip_keeps_both_sides_of_an_amendment(tmp=None):
    import os, tempfile
    with tempfile.TemporaryDirectory() as d:
        saved = os.environ.get("STOCKS_CACHE_DIR")
        os.environ["STOCKS_CACHE_DIR"] = d
        try:
            # module-level import of market_data may win; only run the check
            # when the cache path actually lands in the temp dir
            path = ins.record_cache_path("TEST")
            if str(d) not in str(path):
                return
            ins.save_records("TEST", records("amend_original.xml"))
            ins.save_records("TEST", records("amend_amendment.xml"))
            back = ins.load_records("TEST")
            assert len(back) == 2, f"cache lost a record: {len(back)}"
            types = sorted(r["document_type"] for r in back)
            assert types == ["4", "4/A"], types
            s = summarize(back)
            assert s["purchases"]["transactions"] == 1
            assert s["purchases"]["usd_total"] == 102_500.0
        finally:
            if saved is None:
                os.environ.pop("STOCKS_CACHE_DIR", None)
            else:
                os.environ["STOCKS_CACHE_DIR"] = saved


def test_all_fixtures_parse_without_raising():
    """Any *.xml here, synthetic or real, must parse or report an error."""
    seen = 0
    for path in sorted(FIX.glob("*.xml")):
        out = ins.parse_report(path.read_text("utf-8"), accession=path.stem,
                               filed_at="2026-11-04T22:30:00Z")
        assert isinstance(out["records"], list), path.name
        if not path.name.startswith("broken_"):
            assert out["meta"]["error"] is None, (path.name, out["meta"]["error"])
        seen += 1
    assert seen >= 10, f"only {seen} fixtures found"


def test_real_fixtures_if_present_report_their_plan_element():
    """When real filings have been saved, print which element carried the
    10b5-1 flag. Informational: it does not fail when none are present."""
    real = sorted(FIX.glob("real_*.xml"))
    if not real:
        print("      (no real_*.xml fixtures saved yet -- element name unverified)")
        return
    found = {}
    for path in real:
        out = ins.parse_report(path.read_text("utf-8"), accession=path.stem,
                               filed_at="2026-11-04T22:30:00Z")
        for name in out["meta"]["plan_flag_elements"]:
            found[name] = found.get(name, 0) + 1
    print(f"      10b5-1 elements seen in real filings: {found or 'none'}")


# ── runner ─────────────────────────────────────────────────────────────────

def main():
    verbose = "-v" in sys.argv
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = []
    for name, fn in tests:
        try:
            fn()
            if verbose:
                print(f"  ok   {name}")
        except AssertionError as e:
            failed.append((name, f"assertion: {e}"))
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            failed.append((name, f"{type(e).__name__}: {e}"))
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
    if failed:
        print("\nfailures:")
        for name, why in failed:
            print(f"  {name}: {why}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

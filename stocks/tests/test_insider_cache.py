#!/usr/bin/env python3
"""Request-budget and cache tests (handoff test item 16).

The network is faked at the single function that opens a connection
(_sec_get), but the caching is the pipeline's real
market_data.cached_fetch, writing to a temporary cache directory. So this
measures the actual request behaviour, not a mock of it.

    python test_insider_cache.py [-v]
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

FIX = HERE / "fixtures" / "insider"

#: 30 tickers, as the handoff's test item 16 specifies.
BATCH = [f"TK{i:02d}" for i in range(30)]

#: Form 4 filings per company in the window. Chosen to be realistic rather
#: than kind: a large cap with an active board files this many in 180 days.
FILINGS_PER_TICKER = 8


def build_env(tmpdir):
    """Point market_data's cache at tmpdir and import both modules fresh."""
    os.environ["STOCKS_CACHE_DIR"] = str(tmpdir)
    for name in ("market_data", "insider_filings"):
        sys.modules.pop(name, None)
    import market_data            # noqa: F401
    import insider_filings as ins
    return ins


def fake_sec(ins, calls):
    """Replace the one network function. Records every URL it is asked for."""
    tickers = {t: str(1000 + i) for i, t in enumerate(BATCH)}
    sample = (FIX / "buy_open_market.xml").read_text("utf-8")

    def _get(url, timeout=30):
        calls.append(url)
        ins._requests_made[0] += 1
        if "company_tickers.json" in url:
            return json.dumps({str(i): {"ticker": t, "cik_str": int(c)}
                               for i, (t, c) in enumerate(tickers.items())}
                              ).encode()
        if "/submissions/" in url:
            cik = url.split("CIK")[1].split(".json")[0]
            recent = {"form": [], "accessionNumber": [], "filingDate": [],
                      "acceptanceDateTime": [], "primaryDocument": []}
            for n in range(FILINGS_PER_TICKER):
                recent["form"].append("4")
                recent["accessionNumber"].append(f"{cik}-26-{n:06d}")
                recent["filingDate"].append("2026-11-03")
                recent["acceptanceDateTime"].append("2026-11-04T22:30:15.000Z")
                recent["primaryDocument"].append("xslF345X06/form4.xml")
            return json.dumps({"filings": {"recent": recent}}).encode()
        return sample.encode()

    ins._sec_get = _get
    return ins


def run_batch(ins, tickers):
    out = []
    for t in tickers:
        out.append(ins.fetch_records(t, lookback_days=180))
    return out


def test_cold_batch_request_budget_and_warm_rerun_is_zero():
    tmp = Path(tempfile.mkdtemp())
    try:
        ins = build_env(tmp)
        os.environ["SEC_USER_AGENT"] = "test-agent (offline test)"
        calls = []
        fake_sec(ins, calls)

        # ── cold ──────────────────────────────────────────────────────────
        ins.reset_request_count()
        cold = run_batch(ins, BATCH)
        cold_total = ins.request_count()
        assert all(r["state"] == "computed" for r in cold), \
            [r["state"] for r in cold if r["state"] != "computed"][:3]

        per_ticker = cold_total / len(BATCH)
        # The ticker->CIK map is ONE request for the whole batch, not one per
        # ticker: it is cached under a single key.
        map_calls = sum(1 for u in calls if "company_tickers.json" in u)
        assert map_calls == 1, f"ticker map fetched {map_calls} times"

        index_calls = sum(1 for u in calls if "/submissions/" in u)
        assert index_calls == len(BATCH), index_calls

        doc_calls = sum(1 for u in calls if "/Archives/" in u)
        assert doc_calls == len(BATCH) * FILINGS_PER_TICKER, doc_calls

        # Honest statement of the cost: one request per FILING on a cold
        # cache, which is more than "a handful" for an active name. There is
        # no per-company bulk Form 4 endpoint, so this is the floor.
        expected = 1 + len(BATCH) + len(BATCH) * FILINGS_PER_TICKER
        assert cold_total == expected, (cold_total, expected)
        print(f"      cold: {cold_total} requests for {len(BATCH)} tickers "
              f"({per_ticker:.1f}/ticker at {FILINGS_PER_TICKER} filings each)")

        # ── warm: the whole point ─────────────────────────────────────────
        ins.reset_request_count()
        warm = run_batch(ins, BATCH)
        warm_total = ins.request_count()
        assert warm_total == 0, f"cached rerun still made {warm_total} requests"
        assert all(r["state"] == "computed" for r in warm)
        assert all(r["requests"] == 0 for r in warm)
        print(f"      warm: {warm_total} requests (all served from cache)")

        # and the data survived the round trip
        a = [r for r in cold if r["state"] == "computed"][0]
        b = [r for r in warm if r["state"] == "computed"][0]
        assert len(a["records"]) == len(b["records"]) > 0
    finally:
        os.environ.pop("SEC_USER_AGENT", None)
        os.environ.pop("STOCKS_CACHE_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_immutable_filings_are_not_refetched_when_the_index_refreshes():
    """A new filing must cost ONE document request, not a whole re-download."""
    tmp = Path(tempfile.mkdtemp())
    try:
        ins = build_env(tmp)
        os.environ["SEC_USER_AGENT"] = "test-agent (offline test)"
        calls = []
        fake_sec(ins, calls)

        ins.reset_request_count()
        ins.fetch_records("TK00", lookback_days=180)
        first = ins.request_count()
        assert first == 1 + 1 + FILINGS_PER_TICKER, first

        # force the INDEX to refresh (as the 1-day TTL would), leaving the
        # per-filing caches intact
        ins.reset_request_count()
        calls.clear()
        cik = ins.cik_for_ticker("TK00")
        ins.form4_index("TK00", cik=cik, force_refresh=True)
        ins.fetch_records("TK00", lookback_days=180)
        after = ins.request_count()
        docs = sum(1 for u in calls if "/Archives/" in u)
        assert docs == 0, f"refetched {docs} immutable filings"
        assert after == 1, f"expected just the index refresh, got {after}"
    finally:
        os.environ.pop("SEC_USER_AGENT", None)
        os.environ.pop("STOCKS_CACHE_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_no_network_at_all_without_a_user_agent():
    tmp = Path(tempfile.mkdtemp())
    try:
        ins = build_env(tmp)
        os.environ.pop("SEC_USER_AGENT", None)
        calls = []
        fake_sec(ins, calls)
        ins.reset_request_count()
        out = ins.fetch_records("TK00")
        assert out["state"] == "unavailable", out["state"]
        assert ins.request_count() == 0, "went to the network with no User-Agent"
        assert calls == []
    finally:
        os.environ.pop("STOCKS_CACHE_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_canadian_ticker_costs_no_requests():
    tmp = Path(tempfile.mkdtemp())
    try:
        ins = build_env(tmp)
        os.environ["SEC_USER_AGENT"] = "test-agent (offline test)"
        calls = []
        fake_sec(ins, calls)
        ins.reset_request_count()
        out = ins.fetch_records("DOL.TO")
        assert out["state"] == "not_covered", out["state"]
        assert ins.request_count() == 0, "asked the SEC about a TSX listing"
    finally:
        os.environ.pop("SEC_USER_AGENT", None)
        os.environ.pop("STOCKS_CACHE_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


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
            failed.append((name, str(e))); print(f"  FAIL {name}: {e}")
        except Exception as e:
            failed.append((name, f"{type(e).__name__}: {e}"))
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

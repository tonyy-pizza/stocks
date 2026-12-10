#!/usr/bin/env python3
"""Backward-compatibility and no-scoring-change tests for se.py's insider path.

Handoff test items 12 and 13. Offline: yfinance is stubbed, so nothing here
touches the network, and no fixture financials are needed.

    python test_se_insider_compat.py [-v]

Note on scope: the se.py reachable from this repository is the v5.3 snapshot
in "evaluation scripts/". It has no score_candidate(), no EVALUATOR_VERSION
and no batch JSON writer, so the batch-level parts of items 13 and 14 cannot
be exercised here. What IS exercised is the part that matters most: that the
composite, the rating and the dimension scores are computed by functions that
never receive insider data at all, so no insider state can move them.
"""
import importlib.util
import json
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SE_PATH = REPO / "evaluation scripts" / "se.py"


def load_se():
    """Import se.py with yfinance stubbed out."""
    if "yfinance" not in sys.modules:
        sys.modules["yfinance"] = types.SimpleNamespace(
            Ticker=lambda *a, **k: None)
    spec = importlib.util.spec_from_file_location("se_under_test", SE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


se = load_se()


# ─── a minimal stand-in for Yahoo's insider_purchases DataFrame ────────────

class FakeRow:
    def __init__(self, cols, values):
        self._d = dict(zip(cols, values))

    def __getitem__(self, key):
        return self._d[key]


class FakeTable:
    """Just enough DataFrame for insider_conviction: .empty, .columns,
    .iterrows(). Deliberately not pandas, so the test runs anywhere."""

    def __init__(self, columns, rows):
        self.columns = list(columns)
        self._rows = list(rows)
        self.empty = not self._rows

    def iterrows(self):
        for i, r in enumerate(self._rows):
            yield i, FakeRow(self.columns, r)


COLS = ["Insider Purchases Last 6m", "Shares", "Trans"]

YAHOO_NET_SELLING = FakeTable(COLS, [
    ["Purchases", 12_000, 3],
    ["Sales", 480_000, 11],
    ["Net Shares Purchased (Sold)", -468_000, 14],
    ["Total Insider Shares Held", 3_200_000, None],
    ["% Net Shares Purchased (Sold)", -0.1276, None],
])

YAHOO_NET_BUYING = FakeTable(COLS, [
    ["Purchases", 90_000, 5],
    ["Sales", 10_000, 1],
    ["Net Shares Purchased (Sold)", 80_000, 6],
    ["% Net Shares Purchased (Sold)", 0.0251, None],
])

YAHOO_FLAT = FakeTable(COLS, [
    ["Purchases", 5_000, 1],
    ["Sales", 5_000, 1],
    ["Net Shares Purchased (Sold)", 0, 2],
])

YAHOO_NO_NET = FakeTable(COLS, [
    ["Purchases", 7_000, 2],
    ["Sales", 3_000, 1],
])

YAHOO_EMPTY = FakeTable(COLS, [])


# ─── 12. insider_conviction returns identical dicts ────────────────────────
#
# These expected values were recorded from the UNMODIFIED v5.3 se.py before
# any v5.6 work, by running insider_conviction over the tables above. They are
# the contract: keys, types and values.

EXPECTED = {
    "net_selling": {"buy_sh": 12000.0, "sell_sh": 480000.0, "net_sh": -468000.0,
                    "buy_tx": 3.0, "sell_tx": 11.0, "pct_net": -0.1276,
                    "verdict": "Net selling"},
    "net_buying": {"buy_sh": 90000.0, "sell_sh": 10000.0, "net_sh": 80000.0,
                   "buy_tx": 5.0, "sell_tx": 1.0, "pct_net": 0.0251,
                   "verdict": "Net buying"},
    "flat": {"buy_sh": 5000.0, "sell_sh": 5000.0, "net_sh": 0.0,
             "buy_tx": 1.0, "sell_tx": 1.0, "pct_net": None,
             "verdict": "Neutral / minimal activity"},
    "no_net": {"buy_sh": 7000.0, "sell_sh": 3000.0, "net_sh": 4000.0,
               "buy_tx": 2.0, "sell_tx": 1.0, "pct_net": None,
               "verdict": "Net buying"},
}

CASES = {"net_selling": YAHOO_NET_SELLING, "net_buying": YAHOO_NET_BUYING,
         "flat": YAHOO_FLAT, "no_net": YAHOO_NO_NET}


def test_insider_conviction_keys_are_unchanged():
    got = se.insider_conviction({"insider_purchases": YAHOO_NET_SELLING})
    assert got is not None
    assert set(got) == {"buy_sh", "sell_sh", "net_sh", "buy_tx", "sell_tx",
                        "pct_net", "verdict"}, sorted(got)


def test_insider_conviction_returns_identical_dicts():
    for name, table in CASES.items():
        got = se.insider_conviction({"insider_purchases": table})
        assert got == EXPECTED[name], (
            f"{name}:\n  got      {json.dumps(got, sort_keys=True, default=str)}"
            f"\n  expected {json.dumps(EXPECTED[name], sort_keys=True, default=str)}")


def test_insider_conviction_none_cases_unchanged():
    assert se.insider_conviction({}) is None
    assert se.insider_conviction({"insider_purchases": None}) is None
    assert se.insider_conviction({"insider_purchases": YAHOO_EMPTY}) is None
    # a table with no usable rows
    junk = FakeTable(COLS, [["Total Insider Shares Held", 1_000, None]])
    assert se.insider_conviction({"insider_purchases": junk}) is None


def test_insider_conviction_never_raises():
    class Explodes:
        empty = False
        columns = ["a", "b", "c"]

        def iterrows(self):
            raise RuntimeError("boom")

    assert se.insider_conviction({"insider_purchases": Explodes()}) is None


# ─── 13. no scoring change ─────────────────────────────────────────────────

def test_scoring_functions_do_not_receive_insider_data():
    """Structural guarantee: the composite cannot depend on something the
    functions that build it are never given."""
    import inspect
    for fn in (se.build_scores, se.rate):
        params = list(inspect.signature(fn).parameters)
        for p in params:
            assert "ins" not in p.lower(), f"{fn.__name__} takes {p!r}"
    src = inspect.getsource(se.evaluate)
    build_call = [l for l in src.splitlines() if "build_scores(" in l]
    assert build_call, "could not find the build_scores call in evaluate()"
    assert "ins" not in build_call[0].replace("insider", ""), \
        f"evaluate() passes insider data into scoring: {build_call[0].strip()}"


#: Keys taken from build_scores() itself, not guessed: pe, fwd_pe, ev_ebitda,
#: ps, pb, peg, gross_margin, op_margin, roe, roa, roic, rev_growth,
#: eps_growth, fcf_growth, debt_eq, curr_ratio, quick_ratio, int_coverage,
#: fcf_quality, pos_52w, sector, peg_excluded.
FROZEN_METRICS = {
    "sector": "Technology", "peg_excluded": False,
    "pe": 22.0, "fwd_pe": 19.0, "ev_ebitda": 14.0, "ps": 4.2, "pb": 6.1,
    "peg": 1.6,
    "gross_margin": 0.46, "op_margin": 0.22, "roe": 0.28, "roa": 0.14,
    "roic": 0.19,
    "rev_growth": 0.11, "eps_growth": 0.14, "fcf_growth": 0.09,
    "debt_eq": 0.45, "curr_ratio": 1.8, "quick_ratio": 1.3,
    "int_coverage": 18.0, "fcf_quality": 1.1,
    "pos_52w": 0.62,
    "beta": 1.12, "runway_months": None,
}

FROZEN_FRAMEWORKS = {
    "pio": {"score": 7, "max": 9, "label": "Strong", "signals": []},
    "alt": {"score": 3.4, "zone": "Safe", "warning": None},
    "gra": {"mos": 12.0},
    "mag": {"combined": 18.0},
    "dc": {"base": {"upside": 14.0}},
}


def _frozen_scores():
    f = FROZEN_FRAMEWORKS
    return se.build_scores(dict(FROZEN_METRICS), dict(f["pio"]), dict(f["alt"]),
                           dict(f["gra"]), dict(f["mag"]),
                           {"base": dict(f["dc"]["base"])})


def test_composite_and_dims_are_stable_across_insider_states():
    """The same frozen financials must give a byte-identical composite,
    rating and dims whatever the insider summary says."""
    baseline = _frozen_scores()
    gold = json.dumps(baseline, sort_keys=True)

    insider_states = [
        None,
        {"verdict": "Net selling", "buy_sh": 0, "sell_sh": 9e6, "net_sh": -9e6,
         "buy_tx": 0, "sell_tx": 20, "pct_net": -0.4},
        {"verdict": "Net buying", "buy_sh": 9e6, "sell_sh": 0, "net_sh": 9e6,
         "buy_tx": 20, "sell_tx": 0, "pct_net": 0.4},
        {"verdict": "Neutral / minimal activity"},
        {"state": "not_covered", "source": "sec_form4"},
        {"state": "unavailable", "source": "yahoo_summary"},
        {"state": "computed", "cluster_buying": True, "cluster_selling": True},
    ]
    for ins in insider_states:
        sc = _frozen_scores()
        se.position_guidance(dict(FROZEN_METRICS), sc, ins)   # may read ins
        now = json.dumps(sc, sort_keys=True)
        assert now == gold, f"insider state {ins!r} moved the score:\n{gold}\n{now}"


def test_position_guidance_flag_count_can_move_the_guidance_string():
    """Documented coupling, not a bug to hide.

    position_guidance() gates its top tier on `len(flags) <= 1`, so ADDING or
    REMOVING an insider flag can flip a high scorer between "Core" and
    "Accumulate". The composite and rating never move, but the guidance
    sentence can. This test pins the behaviour so a future change to the
    insider flags is a deliberate decision rather than a surprise.
    """
    clean = {"sector": "Technology", "beta": 1.0, "debt_eq": 0.2,
             "pos_52w": 0.5, "peg_excluded": False, "runway_months": None}
    sc = {"composite": 8.7, "dims": {"Valuation": 7.0}}

    no_flag = se.position_guidance(dict(clean), sc, None)
    assert no_flag["risk_flags"] == [], no_flag["risk_flags"]
    assert no_flag["guide"].startswith("Core"), no_flag["guide"]

    selling = se.position_guidance(dict(clean), sc, {"verdict": "Net selling"})
    assert "insider net selling" in selling["risk_flags"]
    assert selling["guide"].startswith("Core"), (
        "one flag should still allow the top tier")

    # a second flag tips it out of the top tier -- this is the coupling
    two = dict(clean, beta=1.5)
    tipped = se.position_guidance(two, sc, {"verdict": "Net selling"})
    assert len(tipped["risk_flags"]) == 2, tipped["risk_flags"]
    assert tipped["guide"].startswith("Accumulate"), tipped["guide"]


def test_rate_is_a_pure_function_of_composite_and_dims():
    for comp in (3.0, 4.5, 5.9, 7.2, 8.6, 9.4):
        for val in (4.0, 6.5):
            a = se.rate(comp, {"Valuation": val})
            b = se.rate(comp, {"Valuation": val})
            assert a == b


# ─── runner ────────────────────────────────────────────────────────────────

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
            failed.append((name, str(e)))
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            failed.append((name, f"{type(e).__name__}: {e}"))
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

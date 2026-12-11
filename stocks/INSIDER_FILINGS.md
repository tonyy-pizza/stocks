# insider_filings.py — usage

Form 4 insider activity from SEC EDGAR. Informational: it does not touch the
composite score. Not yet wired into `se.py`.

## Setup

Put `insider_filings.py` beside `market_data.py` (on your machine, the flat
`stocks\` folder). It imports `market_data` for caching when it is importable
and falls back to a direct call when it is not, so it also runs standalone.

The SEC asks automated clients to identify themselves. Nothing is hard-coded:

```
setx SEC_USER_AGENT "Joey <you@example.com>"
```

Without it, every SEC call is skipped with state `unavailable` and a message
saying how to set it. It never raises and never guesses a contact address.

## The verification run

```
python insider_filings.py AAPL --days 180 --save-fixtures fixtures_real
```

That prints the transaction table, the summary, **which element carried the
10b5-1 flag**, and saves the raw XML so the filings can be kept as fixtures.

Other flags: `--as-of YYYY-MM-DD` (point-in-time), `--cached` (read the
on-disk records, no network), `--json`.

## States

The old report said "no insider transaction data" for four different facts.
These are now distinct:

| state | means |
|---|---|
| `computed` | open-market transactions found in the window |
| `no_activity` | company files Form 4, nothing open-market in the window |
| `not_covered` | cannot file Form 4 — a `.TO`/`.V`/`.CN`/`.NE` or other foreign listing, or not in the SEC ticker list |
| `unavailable` | the SEC could not be read, or `SEC_USER_AGENT` is unset |

`unavailable` is never reported as `not_covered`. A refused request is not
evidence about a company, and conflating them is what made the old output
misleading.

## Tuning constants

These are the handoff's proposed values, **unconfirmed**. They are arguments
to `insider_activity()`, not module globals, so they belong beside se.py's
other tuning constants when it is wired up:

```python
INSIDER_LOOKBACK_DAYS        = 180
INSIDER_CLUSTER_MIN_BUYERS   = 3
INSIDER_CLUSTER_WINDOW_DAYS  = 30
INSIDER_MIN_PURCHASE_USD     = 10_000      # listed below this, not counted
INSIDER_SELL_CLUSTER_MIN     = 3
INSIDER_SELL_CLUSTER_MIN_USD = 1_000_000
```

A purchase with no price on the filing is **not** dropped by the minimum: we
cannot show it is small. It is counted and reported under `usd_unknown`.

## Request cost

Measured on a 30-ticker batch at 8 filings each: **271 requests cold** (9.0
per ticker; the ticker→CIK map is one request for the whole batch), **0 on a
cached rerun**. A newly filed Form 4 costs one index refresh plus one
document — accepted filings are immutable and cached for a year.

This scales with filing count, not ticker count. A name filing 100 Form 4s in
180 days costs ~100 requests on a cold cache. There is no per-company bulk
Form 4 endpoint, so that is the floor; `MAX_FILINGS_PER_TICKER` (default 60,
`SEC_MAX_FILINGS`) is the ceiling that stops one busy name running away with
the budget.

## Tests

```
cd stocks/tests
python test_insider_filings.py      # 45 — parsing, aggregation, states
python test_se_insider_compat.py    # 8  — insider_conviction unchanged, no scoring change
python test_insider_cache.py        # 4  — request budget, cached rerun
```

All offline. See `tests/README_insider_fixtures.md` for fixture provenance and
what is still unverified.

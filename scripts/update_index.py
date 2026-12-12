#!/usr/bin/env python3
"""Update the Monkey Pig Index value from the day's closing prices.

Writes index-value.json in the repo root:
  {"date": "2026-12-02", "value": 18203.24, "change_pct": 0.42,
   "closes": {"NVDA": 156.67, ...}, "shares": {"NVDA": 10, ...}}

Rule (Brenden, Dec 1 2026): shares by EBITA rank, 10 down to 1.
Value = sum(shares x close). Change % is vs the previous trading day's
value, computed from the previous closes with the same shares.

Share counts: fetched as CSV from the "Monkey Pig Index Shares" Google
Sheet, which the weekly ranking check maintains (anyone-with-link view;
the table is the same share counts published on the wiki). The fetched
table is used only if it contains exactly the 10 tickers with shares a
permutation of 1..10 (sum 55); otherwise the shares from the existing
index-value.json in the repo checkout are kept (last known good), and
only if that is missing/invalid are the hardcoded FALLBACK_SHARES below
used; the reason is logged either way. This keeps ranking changes
flowing to the ticker without a repo edit, and never lets a bad sheet
publish a wrong share table.

Split guard: if any one stock moves more than 35% in a day, that is almost
certainly a stock split, not a real move. The script refuses to publish and
exits non-zero instead of writing a wrong index. A split needs a manual
share-table edit (the forward-only split rule is still unconfirmed).

Price sources (free, no key): Yahoo Finance chart API first, Stooq daily
history CSV as fallback. Stdlib only. A global 5-minute deadline aborts
the run if any source hangs past its per-request timeout (a trickling
server can defeat the 30s socket timeout), so a stuck run fails fast
instead of hanging the Action for hours.

Usage:
  python3 scripts/update_index.py            # fetch, compute, write JSON
  python3 scripts/update_index.py --self-test # verify math on Dec 1 closes
"""
import csv
import io
import json
import signal
import sys
import urllib.request
from datetime import date

FALLBACK_SHARES = {
    "NVDA": 10, "MSFT": 9, "AAPL": 8, "GOOGL": 7, "MU": 6,
    "TSM": 5, "VZ": 4, "T": 3, "TSLA": 2, "INTC": 1,
}
# Active share table; replaced by load_shares() in main(). --self-test
# uses the fallback so it never touches the network.
SHARES = dict(FALLBACK_SHARES)
SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1wLeDwRwpcJwkv-GKwl86EDoCEpPRgCuFUaien6Dyeas"
    "/export?format=csv&gid=0"
)
# Stooq symbols: TSM is an ADR, T is AT&T.
STOOQ = {
    "NVDA": "nvda.us", "MSFT": "msft.us", "AAPL": "aapl.us",
    "GOOGL": "googl.us", "MU": "mu.us", "TSM": "tsm.us",
    "VZ": "vz.us", "T": "t.us", "TSLA": "tsla.us", "INTC": "intc.us",
}
YAHOO = {
    "NVDA": "NVDA", "MSFT": "MSFT", "AAPL": "AAPL", "GOOGL": "GOOGL",
    "MU": "MU", "TSM": "TSM", "VZ": "VZ", "T": "T", "TSLA": "TSLA",
    "INTC": "INTC",
}
# Dec 1, 2026 closes, as Brenden confirmed them in chat. Used only by
# --self-test. NOTE: the true sum of these closes is 18,203.27, not the
# 18,203.24 published on the wiki — the chat's GOOGL line said
# 7 x $299.98 = $2,099.83, but 7 x 299.98 = $2,099.86. A 3-cent slip in
# that one line, inherited by the total. The script computes the true sum;
# see README for the one-line fix choice.
DEC1_CLOSES = {
    "NVDA": 156.67, "MSFT": 475.46, "AAPL": 351.19, "GOOGL": 299.98,
    "MU": 731.58, "TSM": 378.32, "VZ": 46.80, "T": 22.77,
    "TSLA": 424.46, "INTC": 62.54,
}
SPLIT_GUARD_PCT = 35.0
GLOBAL_TIMEOUT_SECS = 300


class GlobalTimeout(Exception):
    pass


def _on_timeout(signum, frame):
    raise GlobalTimeout("global 5-minute deadline hit — a price source hung")


def index_value(closes):
    return round(sum(SHARES[t] * closes[t] for t in SHARES), 2)


def validate_shares(shares):
    """Return shares in canonical ticker order, or raise ValueError."""
    if set(shares) != set(FALLBACK_SHARES):
        raise ValueError(f"tickers {sorted(shares)} != the 10 index tickers")
    if sorted(shares.values()) != list(range(1, 11)):
        raise ValueError(f"shares {sorted(shares.values())} are not 1..10")
    if sum(shares.values()) != 55:
        raise ValueError("shares do not sum to 55")
    return {t: int(shares[t]) for t in FALLBACK_SHARES}


def parse_sheet_shares(csv_text):
    """Extract the share table from the sheet's CSV export.

    Expected shape: a "ticker,shares" header row, then one row per
    ticker. Anything else raises, and the caller falls back.
    """
    shares = {}
    for row in csv.reader(io.StringIO(csv_text)):
        if len(row) < 2:
            continue
        ticker = row[0].strip().upper()
        if ticker == "TICKER" or not ticker:
            continue
        shares[ticker] = int(row[1].strip())
    if len(shares) != 10:
        raise ValueError(f"found {len(shares)} ticker entries, expected 10")
    return validate_shares(shares)


def load_shares():
    """Fetch share counts from the sheet; fall back if unavailable."""
    try:
        req = urllib.request.Request(
            SHEET_CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read(1_000_001)
        if len(body) > 1_000_000:
            raise ValueError("sheet CSV larger than 1MB cap")
        shares = parse_sheet_shares(body.decode("utf-8", "replace"))
        print(f"shares: from sheet {shares}", flush=True)
        return shares
    except Exception as exc:
        print(f"shares: sheet fetch/parse failed ({exc})", file=sys.stderr,
              flush=True)
    try:
        with open("index-value.json") as fh:
            shares = validate_shares(json.load(fh)["shares"])
        print(f"shares: keeping last published {shares}", flush=True)
        return shares
    except Exception as exc:
        print(f"shares: no usable index-value.json ({exc}); "
              f"using fallback {FALLBACK_SHARES}", file=sys.stderr,
              flush=True)
        return dict(FALLBACK_SHARES)


def fetch_stooq(symbol):
    """Return (date_str, close, prev_close) from Stooq daily history."""
    url = f"https://stooq.com/q/d/l/?s={STOOQ[symbol]}&i=d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rows = list(csv.DictReader(io.StringIO(resp.read().decode("utf-8"))))
    rows = [r for r in rows if r.get("Close")]
    if len(rows) < 2:
        raise ValueError(f"stooq: too few rows for {symbol}")
    last, prev = rows[-1], rows[-2]
    return last["Date"], float(last["Close"]), float(prev["Close"])


def fetch_yahoo(symbol):
    """Return (date_str, close, prev_close) from Yahoo chart API."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{YAHOO[symbol]}?range=5d&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    result = data["chart"]["result"][0]
    stamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    pairs = [(s, c) for s, c in zip(stamps, closes) if c is not None]
    if len(pairs) < 2:
        raise ValueError(f"yahoo: too few closes for {symbol}")
    (s1, c1), (s0, c0) = pairs[-1], pairs[-2]
    d = date.fromtimestamp(s1).isoformat()
    return d, float(c1), float(c0)


def fetch_all():
    closes, prev_closes, trade_date = {}, {}, None
    for symbol in SHARES:
        print(f"fetching {symbol}...", flush=True)
        last_error = None
        for name, fetcher in (("yahoo", fetch_yahoo), ("stooq", fetch_stooq)):
            try:
                print(f"  {name}...", flush=True)
                d, close, prev = fetcher(symbol)
                print(f"  {name}: {close} (prev {prev})", flush=True)
                break
            except Exception as exc:  # try the next source
                print(f"  {name} failed: {exc}", flush=True)
                last_error = exc
        else:
            raise RuntimeError(f"no price for {symbol}: {last_error}")
        if trade_date is None:
            trade_date = d
        elif d != trade_date:
            raise RuntimeError(
                f"date mismatch: {symbol} is {d}, others are {trade_date}")
        closes[symbol] = close
        prev_closes[symbol] = prev
    return trade_date, closes, prev_closes


def self_test():
    value = index_value(DEC1_CLOSES)
    # True sum of the Dec 1 closes. The wiki's published base is 18,203.24,
    # 3 cents lower, because the chat's GOOGL product line was $2,099.83
    # instead of $2,099.86 (see DEC1_CLOSES note above).
    assert value == 18203.27, f"self-test failed: got {value}"
    sample = "ticker,shares\n" + "\n".join(
        f"{t},{v}" for t, v in FALLBACK_SHARES.items()) + "\n"
    assert parse_sheet_shares(sample) == FALLBACK_SHARES
    print(f"self-test OK: Dec 1 closes -> {value:,.2f}; shares parser OK")
    return 0


def main():
    global SHARES
    if "--self-test" in sys.argv:
        return self_test()
    signal.signal(signal.SIGALRM, _on_timeout)
    signal.alarm(GLOBAL_TIMEOUT_SECS)
    try:
        SHARES = load_shares()
        trade_date, closes, prev_closes = fetch_all()
    except GlobalTimeout as exc:
        print(f"TIMEOUT: {exc}", file=sys.stderr)
        return 3
    finally:
        signal.alarm(0)
    for symbol in SHARES:
        move = (closes[symbol] - prev_closes[symbol]) / prev_closes[symbol] * 100
        if abs(move) > SPLIT_GUARD_PCT:
            print(f"REFUSING: {symbol} moved {move:+.1f}% in a day — "
                  "likely a stock split. Share table needs a manual fix first.",
                  file=sys.stderr)
            return 2
    value = index_value(closes)
    prev_value = index_value(prev_closes)
    change_pct = round((value - prev_value) / prev_value * 100, 2)
    payload = {
        "date": trade_date,
        "value": value,
        "change_pct": change_pct,
        "closes": closes,
        "shares": SHARES,
    }
    with open("index-value.json", "w") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    print(f"{trade_date}: index {value:,.2f} ({change_pct:+.2f}%)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

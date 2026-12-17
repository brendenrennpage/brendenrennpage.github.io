#!/usr/bin/env python3
"""Monkey Pig Index — automated ranking + aggregate updater.

Runs inside GitHub Actions (see .github/workflows/update-ranking.yml).
No human/Muse involvement: fetches SEC EDGAR XBRL company-concept data
for the ten companies, recomputes trailing-twelve-month (TTM) EBITA,
re-ranks, assigns index shares (#1 = 10 ... #10 = 1), computes the
aggregate numbers shown on the index/aggregate tables, and writes
ranking-data.json in the repo root. The workflow commits that file,
GitHub Pages serves it, and the wiki fetches it live on every load
(hardcoded values in index.html remain only as an offline fallback).

EBITA definition (same as the manual Dec 2026 ranking):
  GAAP operating income + amortization of intangible assets where the
  filing separates it in XBRL; otherwise operating-income basis, labelled.
TTM = latest fiscal year + current year-to-date - prior year-to-date,
or the sum of the latest four quarters, whichever ends most recently.

Safety rules:
  - Any company that fails to fetch/compute keeps its previous JSON value.
  - A >50% TTM EBITA move vs the previous value is rejected as a likely
    tagging error and the previous value is kept (flagged in the JSON).
  - SEC fair-access: descriptive User-Agent, <= ~2 requests/second.
Zero cost: SEC EDGAR and GitHub Actions free tier only.
"""
import gzip
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "ranking-data.json")
UA = {"User-Agent": "MonkeyPigIndex ranking updater (brenden.renn1@gmail.com)",
      "Accept-Encoding": "gzip"}

# ticker: (display name, wiki slug, group, CIK)
COMPANIES = {
    "NVDA": ("Nvidia", "nvidia", "Monkey", 1045810),
    "MSFT": ("Microsoft", "microsoft", "Pig", 789019),
    "AAPL": ("Apple", "apple", "Monkey", 320193),
    "GOOGL": ("Alphabet", "alphabet", "Monkey", 1652044),
    "MU": ("Micron", "micron", "Monkey", 723125),
    "TSM": ("TSMC", "tsmc", "Monkey", 1046179),
    "VZ": ("Verizon", "verizon", "Pig", 732712),
    "T": ("AT&T", "att", "Pig", 732717),
    "TSLA": ("Tesla", "tesla", "Pig", 1318605),
    "INTC": ("Intel", "intel", "Pig", 50863),
}

# Concept candidates, tried in order. (taxonomy, tag)
CONCEPTS = {
    "operating_income": [("us-gaap", "OperatingIncomeLoss"),
                         ("ifrs-full", "ProfitLossFromOperatingActivities")],
    "amortization": [("us-gaap", "AmortizationOfIntangibleAssets"),
                     ("us-gaap", "AmortizationOfAcquiredIntangibleAssets")],
    "revenue": [("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                ("us-gaap", "Revenues"), ("us-gaap", "SalesRevenueNet"),
                ("ifrs-full", "Revenue")],
    "ocf": [("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
            ("ifrs-full", "CashFlowsFromUsedInOperatingActivities")],
    "capex": [("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"),
              ("us-gaap", "PaymentsToAcquireProductiveAssets"),
              ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities")],
    "rd": [("us-gaap", "ResearchAndDevelopmentExpense")],
    "cash": [("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
             ("ifrs-full", "CashAndCashEquivalents")],
    "st_investments": [("us-gaap", "ShortTermInvestments"),
                       ("us-gaap", "AvailableForSaleSecuritiesCurrent")],
    "debt_noncurrent": [("us-gaap", "LongTermDebtNoncurrent"),
                        ("us-gaap", "LongTermDebt")],
    "debt_current": [("us-gaap", "LongTermDebtCurrent"),
                     ("us-gaap", "DebtCurrent")],
}

_cache = {}


def fetch_concept(cik, taxonomy, tag):
    key = (cik, taxonomy, tag)
    if key in _cache:
        return _cache[key]
    url = ("https://data.sec.gov/api/xbrl/companyconcept/"
           f"CIK{cik:010d}/{taxonomy}/{tag}.json")
    result = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            result = json.loads(raw)
            break
        except Exception as e:  # 404 = company doesn't tag this concept
            if "404" in str(e):
                break
            time.sleep(2 * (attempt + 1))
    time.sleep(0.2)  # SEC fair access: well under 10 req/s with latency
    _cache[key] = result
    return result


def entries(cik, concept):
    """USD entries for the concept candidate with the most recent data.

    Companies switch tags over time (e.g. NVDA/GOOGL revenue moved from
    RevenueFromContractWithCustomerExcludingAssessedTax to Revenues);
    picking the first tagged candidate would silently use stale years.
    """
    best, best_tag, best_end = [], None, ""
    for taxonomy, tag in CONCEPTS[concept]:
        data = fetch_concept(cik, taxonomy, tag)
        if data and data.get("units", {}).get("USD"):
            es = data["units"]["USD"]
            end = max(e["end"] for e in es)
            if end > best_end:
                best, best_tag, best_end = es, f"{taxonomy}:{tag}", end
    return best, best_tag


def _days(e):
    return (date.fromisoformat(e["end"]) - date.fromisoformat(e["start"])).days


def _dedupe(es):
    """Latest-filed value per (start, end) period."""
    best = {}
    for e in es:
        if "start" not in e:
            continue
        k = (e["start"], e["end"])
        if k not in best or e.get("filed", "") > best[k].get("filed", ""):
            best[k] = e
    return list(best.values())


def ttm(es):
    """Trailing twelve months. Returns (value_usd, period_end, accession) or None."""
    es = _dedupe(es)
    if not es:
        return None
    candidates = []
    # Sum of latest four distinct quarters (~90 days each).
    quarters = {}
    for e in es:
        if 70 <= _days(e) <= 110:
            if e["end"] not in quarters or e["filed"] > quarters[e["end"]]["filed"]:
                quarters[e["end"]] = e
    qs = sorted(quarters.values(), key=lambda e: e["end"], reverse=True)
    if len(qs) >= 4:
        top = qs[:4]
        span = (date.fromisoformat(top[0]["end"]) -
                date.fromisoformat(top[-1]["start"])).days
        if 330 <= span <= 400:
            candidates.append((sum(e["val"] for e in top), top[0]["end"],
                               top[0].get("accn")))
    # Latest fiscal year + current YTD - prior YTD.
    annuals = [e for e in es if 330 <= _days(e) <= 400]
    if annuals:
        fy = max(annuals, key=lambda e: e["end"])
        candidates.append((fy["val"], fy["end"], fy.get("accn")))
        ytds = [e for e in es if e["end"] > fy["end"] and _days(e) < 330]
        if ytds:
            cur = max(ytds, key=lambda e: e["end"])
            # Prior-year YTD: same duration, ending ~1 year earlier.
            prior = [e for e in es
                     if abs(_days(e) - _days(cur)) <= 10
                     and 300 <= (date.fromisoformat(cur["end"]) -
                                 date.fromisoformat(e["end"])).days <= 430]
            if prior:
                pri = max(prior, key=lambda e: e["end"])
                candidates.append((fy["val"] + cur["val"] - pri["val"],
                                   cur["end"], cur.get("accn")))
    if not candidates:
        return None
    return max(candidates, key=lambda c: c[1])


def latest_instant(es):
    """Latest balance-sheet (instant) value."""
    inst = [e for e in es if "start" not in e]
    if not inst:
        return None
    e = max(inst, key=lambda x: (x["end"], x.get("filed", "")))
    return e["val"], e["end"]


def b(usd):
    return round(usd / 1e9, 2) if usd is not None else None


def company_numbers(ticker, cik):
    out = {}
    oi_es, oi_tag = entries(cik, "operating_income")
    oi = ttm(oi_es)
    if not oi:
        raise ValueError(f"{ticker}: no TTM operating income")
    out["operating_income_b"] = b(oi[0])
    out["period_end"] = oi[1]
    out["accession"] = oi[2]
    out["operating_income_tag"] = oi_tag

    am_es, am_tag = entries(cik, "amortization")
    am = ttm(am_es) if am_es else None
    # Only add amortization measured over a comparable TTM window.
    if am and am[1] >= oi[1][:4] and abs(
            (date.fromisoformat(oi[1]) - date.fromisoformat(am[1])).days) <= 200:
        out["amortization_b"] = b(am[0])
        out["basis"] = f"Operating income + intangible amortization ({am_tag})"
        out["ttm_ebita_b"] = round(out["operating_income_b"] +
                                   out["amortization_b"], 2)
    else:
        out["amortization_b"] = None
        out["basis"] = "Operating-income basis (amortization not separated in XBRL)"
        out["ttm_ebita_b"] = out["operating_income_b"]

    for concept, field in [("revenue", "revenue_ttm_b"), ("ocf", "ocf_ttm_b"),
                           ("capex", "capex_ttm_b"), ("rd", "rd_ttm_b")]:
        es, _ = entries(cik, concept)
        v = ttm(es) if es else None
        out[field] = b(v[0]) if v else None
    out["fcf_ttm_b"] = (round(out["ocf_ttm_b"] - out["capex_ttm_b"], 2)
                        if out["ocf_ttm_b"] is not None
                        and out["capex_ttm_b"] is not None else None)

    cash_es, _ = entries(cik, "cash")
    st_es, _ = entries(cik, "st_investments")
    cash = latest_instant(cash_es)
    st = latest_instant(st_es)
    out["cash_st_b"] = (round(b(cash[0]) + (b(st[0]) if st else 0), 2)
                        if cash else None)
    dn_es, _ = entries(cik, "debt_noncurrent")
    dc_es, _ = entries(cik, "debt_current")
    dn, dc = latest_instant(dn_es), latest_instant(dc_es)
    out["debt_b"] = (round((b(dn[0]) if dn else 0) + (b(dc[0]) if dc else 0), 2)
                     if (dn or dc) else None)
    return out


def main():
    previous = {}
    if os.path.exists(OUT):
        try:
            previous = {c["ticker"]: c for c in
                        json.load(open(OUT)).get("companies", [])}
        except Exception:
            previous = {}

    rows, flags = [], []
    for ticker, (name, slug, group, cik) in COMPANIES.items():
        try:
            nums = company_numbers(ticker, cik)
        except Exception as e:
            flags.append(f"{ticker}: fetch/compute failed ({e}); kept previous")
            if ticker not in previous:
                print(flags[-1], file=sys.stderr)
                continue
            rows.append(previous[ticker])
            continue
        prev = previous.get(ticker)
        if prev and prev.get("ttm_ebita_b"):
            old, new = prev["ttm_ebita_b"], nums["ttm_ebita_b"]
            if old and abs(new - old) / abs(old) > 0.5:
                flags.append(f"{ticker}: EBITA move {old} -> {new} >50%, "
                             "rejected as likely tagging error; kept previous")
                rows.append(prev)
                continue
        rows.append({"ticker": ticker, "name": name, "slug": slug,
                     "group": group, "cik": cik, **nums})

    if len(rows) < 10:
        print(f"Only {len(rows)}/10 companies; refusing to publish partial "
              "ranking.", file=sys.stderr)
        return 1

    rows.sort(key=lambda r: r["ttm_ebita_b"], reverse=True)
    for i, r in enumerate(rows):
        r["rank"] = i + 1
        r["shares"] = 10 - i

    def total(field):
        vals = [r[field] for r in rows if r.get(field) is not None]
        return round(sum(vals), 2) if vals else None

    def coverage(field):
        return sum(1 for r in rows if r.get(field) is not None)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "SEC EDGAR XBRL companyconcept API, fetched by GitHub Actions "
                  "(scripts/update_ranking.py). EBITA = GAAP operating income + "
                  "intangible amortization where separated in XBRL, else "
                  "operating-income basis (see per-company basis).",
        "total_ebita_b": total("ttm_ebita_b"),
        "aggregate": {
            "revenue_ttm_b": total("revenue_ttm_b"),
            "ebita_ttm_b": total("ttm_ebita_b"),
            "cash_st_b": total("cash_st_b"),
            "fcf_ttm_b": total("fcf_ttm_b"),
            "capex_ttm_b": total("capex_ttm_b"),
            "rd_ttm_b": total("rd_ttm_b"),
            # Companies included per aggregate (TSMC XBRL is annual-only,
            # carriers don't tag R&D/CapEx the same way). Wiki must not
            # present a partial aggregate as a ten-company total.
            "coverage_of_10": {f: coverage(f) for f in
                               ["revenue_ttm_b", "ttm_ebita_b", "cash_st_b",
                                "fcf_ttm_b", "capex_ttm_b", "rd_ttm_b"]},
        },
        "shares": {r["ticker"]: r["shares"] for r in rows},
        "companies": rows,
        "flags": flags,
    }
    with open(OUT, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    for r in rows:
        print(f"#{r['rank']} {r['ticker']:6s} EBITA ${r['ttm_ebita_b']}B "
              f"shares {r['shares']} period {r['period_end']} [{r['basis']}]")
    print(f"Total EBITA ${payload['total_ebita_b']}B; aggregate "
          f"{payload['aggregate']}")
    for flag in flags:
        print("FLAG:", flag)
    return 0


if __name__ == "__main__":
    sys.exit(main())

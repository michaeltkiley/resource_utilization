#!/usr/bin/env python3
"""Bring the unemployment readings in docs/summary.json up to date with the latest jobs report, without rebuilding the dashboard.

The dashboard is rebuilt only when the upstream models run, which can be weeks after a release. This replaces just the three
measured readings (latest month, latest quarter so far, latest full fourth quarter); the model-based measures and the page are
left as they are. Writes nothing when the readings have not changed.

Usage: python scripts/04_refresh_unemployment.py      (FRED_API_KEY used if set)
"""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
SUMMARY = ROOT / "docs" / "summary.json"

_spec = importlib.util.spec_from_file_location("write_summary", ROOT / "scripts" / "03_write_summary.py")
write_summary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(write_summary)


def fetch_unemployment():
    """[(date, rate)] oldest first. Error messages never include the API URL, which holds the key."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        try:
            r = requests.get("https://api.stlouisfed.org/fred/series/observations",
                             params=dict(series_id="UNRATE", api_key=key, file_type="json"), timeout=60)
            r.raise_for_status()
            return [(o["date"], float(o["value"])) for o in r.json()["observations"] if o["value"] not in (".", "")]
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            print(f"FRED API failed ({code or type(e).__name__}); trying fredgraph.csv")
    r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=UNRATE", timeout=60)
    r.raise_for_status()
    rows = (line.split(",") for line in r.text.strip().splitlines()[1:])
    return [(d, float(v)) for d, v in rows if v not in (".", "")]


def readings(monthly):
    """The three measured entries, in the form 03_write_summary.py writes them."""
    measure = write_summary.measure
    (date, value), (before, previous) = monthly[-1], monthly[-2]
    month = date[:7]
    latest = measure("unemployment_rate", "Unemployment rate", value, "percent", month, month, "official")
    latest["previous"] = {"value": previous, "period": before[:7]}
    out = [latest]

    quarter = write_summary.quarter(date)
    values = [v for d, v in monthly if write_summary.quarter(d) == quarter]
    entry = measure("unemployment_rate_quarter", "Unemployment rate, quarterly average", sum(values) / len(values),
                    "percent", quarter, month, "official")
    out.append({**entry, "months_in_quarter": len(values)})

    decembers = [d[:4] for d, _ in monthly if d[5:7] == "12"]
    if decembers:
        year = decembers[-1]
        values = [v for d, v in monthly if d[:4] == year and d[5:7] in ("10", "11", "12")]
        entry = measure("unemployment_rate_q4", "Unemployment rate, latest full fourth quarter", sum(values) / len(values),
                        "percent", f"{year}Q4", f"{year}-12", "official")
        out.append({**entry, "months_in_quarter": len(values)})
    return out


def refresh(summary, monthly, now):
    """The summary with the measured readings replaced, or None if none of them changed."""
    new = {m["id"]: m for m in readings(monthly)}
    old = {m["id"]: m for m in summary["measures"] if m["id"] in new}

    def key(m):   # what a reader sees; not the fingerprint, which differs between the two writers by rounding alone
        return (round(m["value"], 2), m["target_period"], m.get("months_in_quarter"),
                (m.get("previous") or {}).get("value"))

    if old.keys() == new.keys() and all(key(old[i]) == key(new[i]) for i in new):
        return None
    kept = [new.pop(m["id"], m) for m in summary["measures"]]
    return {**summary, "run_time": now.isoformat(timespec="seconds"), "measures": kept + list(new.values())}


def main():
    updated = refresh(json.loads(SUMMARY.read_text()), fetch_unemployment(), datetime.now(timezone.utc))
    if updated is None:
        print("No new jobs data")
        return
    SUMMARY.write_text(json.dumps(updated, indent=1, allow_nan=False) + "\n")
    print(f"Updated {SUMMARY}")


if __name__ == "__main__":
    main()

"""Write docs/summary.json, the small machine-readable record the website collects across trackers: the latest monthly
unemployment rate, the unemployment-risk readings and the output gaps. Reads the data embedded in the docs/index.html that 01
built, so the summary always says what the page says; estimates nothing. Past values are kept by git history of the file.

Per measure: target_period is what the number is about (a forecast quarter for the outlook), data_through the last data behind
it (the model's starting quarter for the risk measures); inputs_id changes when the value or its periods change.

Usage: python 03_write_summary.py
"""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

DOCS = Path(__file__).resolve().parent.parent / "docs"
MODEL_LABELS = {"full5": "Full Model", "nocredit": "Full Model ex. Credit", "fin2": "Financial Model"}
GAPS = [("cbo", "CBO"), ("bn", "Structural BN"), ("pf", "Structural PF"), ("uc", "Unobserved components")]
YEARS = {"h4": "1yr", "h12": "3yr"}


def quarter(date):
    return str(pd.Period(date, freq="Q"))


def measure(id, label, value, unit, target, through, source):
    inputs_id = hashlib.sha256(json.dumps([id, value, target, through]).encode()).hexdigest()[:16]
    return {"id": id, "label": label, "value": value, "unit": unit, "reference_period": through, "target_period": target,
            "data_through": through, "inputs_id": inputs_id, "source": source, "provenance": "as_published"}


def build(data, now):
    o = data["risk_outlook"]
    month = o["latest"]["date"][:7]
    out = [measure("unemployment_rate", "Unemployment rate", o["latest"]["value"], "percent", month, month, "official")]
    out[0]["previous"] = {"value": o["previous"]["value"], "period": o["previous"]["date"][:7]}
    current = next(r for r in o["rows"] if r["model"] == "nocredit" and r["horizon"] == "h4")   # starts from the newest quarter
    q = quarter(current["start_date"])
    entry = measure("unemployment_rate_quarter", "Unemployment rate, quarterly average", current["start_rate"], "percent", q, month,
                    "official")
    out.append({**entry, "months_in_quarter": current["months_in_start"]})
    for r in o["rows"]:
        h, m = r["horizon"], r["model"]
        start, target = quarter(r["start_date"]), quarter(r["target_date"])
        for i, pct in ((2, "p50"), (3, "p80"), (4, "p90")):
            out.append(measure(f"unrate_{pct}_{YEARS[h]}_{m}", f"Unemployment rate, {pct[1:]}th percentile, {MODEL_LABELS[m]}",
                               r["levels"][i], "percent", target, start, "model"))
    for year, v in data.get("year_end_unrate", {}).items():
        out.append(measure(f"unrate_p50_q4_{year}", f"Unemployment rate, median for {year} Q4, Full Model ex. Credit", v["value"],
                           "percent", f"{year}Q4", v["start"], "model"))
    done = data.get("last_q4_unrate")
    if done:
        entry = measure("unemployment_rate_q4", "Unemployment rate, latest full fourth quarter", done["value"], "percent",
                        f"{done['year']}Q4", f"{done['year']}-12", "official")
        out.append({**entry, "months_in_quarter": done["months"]})
    for h, years in YEARS.items():
        for m, label in MODEL_LABELS.items():
            date = data["risk_latest_by_model"][m]
            value = data[f"risk_prob_{m}_{h}"][data["risk_dates"].index(date)]
            if value is None:
                continue
            threshold = data["risk_pdfs"][h]["threshold"]
            entry = measure(f"prob_sharp_rise_{years}_{m}", f"Chance unemployment rises {threshold:.2f} points or more, {label}",
                            value, "probability", str(pd.Period(date, freq="Q") + (4 if h == "h4" else 12)), quarter(date), "model")
            i = data["risk_dates"].index(date)
            earlier = data[f"risk_prob_{m}_{h}"][i - 4] if i >= 4 else None
            if earlier is not None:
                entry["previous"] = {"value": earlier, "period": quarter(data["risk_dates"][i - 4])}
            out.append({**entry, "threshold_pp": threshold})
    for key, label in GAPS:
        q = quarter(data["dates"][-1])
        out.append(measure(f"output_gap_{key}", f"Output gap, {label}", data[key][-1], "percent_of_potential", q, q,
                           "official" if key == "cbo" else "model"))
    return {"schema": 1, "tracker": "resource_utilization", "run_time": now.isoformat(timespec="seconds"), "status": "ok",
            "code_version": None, "measures": out}


def main():
    html = (DOCS / "index.html").read_text()
    data = json.loads(re.search(r"const DATA = (\{.*?\});\n", html, re.S).group(1))
    summary = build(data, datetime.now(timezone.utc))
    (DOCS / "summary.json").write_text(json.dumps(summary, indent=1, allow_nan=False) + "\n")
    print(f"Wrote {DOCS / 'summary.json'}")


if __name__ == "__main__":
    main()

"""
Build the Resource Utilization dashboard (CBO output gap, EDO BN gap, EDO
PF gap, r* model UC gap) from the latest CBO fetch and the EDO/rstar
projects' current-analysis outputs. Self-contained static page (see
dashboard_template.html).

The Recession and Unemployment Risk tab adds, on top of the upstream
unemployment_risk outputs, a no-credit variant of the Full Model and
fitted outcome distributions, both computed here from upstream's
observables.csv -- see risk_variants.py.

Usage:
    python3 01_build_dashboard.py [--cbo-file PATH] [--edo-file PATH] [--rstar-file PATH]
                                  [--risk-file PATH] [--risk-observables PATH]
"""
import argparse
import csv
import glob
import io
import json
from datetime import date
from pathlib import Path

import os
import sys
import pandas as pd
import requests

import risk_variants

SCRIPT_DIR = Path(__file__).resolve().parent
DASHBOARD_DIR = SCRIPT_DIR.parent
DATA_DIR = DASHBOARD_DIR / "data"
OUT_DIR = DASHBOARD_DIR / "output"
PAGES_OUT = DASHBOARD_DIR / "docs" / "index.html"
EDO_DEFAULT = DASHBOARD_DIR.parent / "edo" / "outputs" / "output_gap.csv"
RSTAR_DEFAULT = DASHBOARD_DIR.parent / "rstar" / "outputs" / "rstar.csv"
RISK_DEFAULT = DASHBOARD_DIR.parent / "unemployment_risk" / "outputs" / "unemployment_risk.csv"
RISK_OBS_DEFAULT = DASHBOARD_DIR.parent / "unemployment_risk" / "data" / "observables.csv"

RISK_COLUMNS = [
    "prob_full5_h4", "prob_fin2_h4", "magnitude_full5_h4",
    "prob_full5_h12", "prob_fin2_h12", "magnitude_full5_h12",
]
NOCREDIT_COLUMNS = [
    "prob_nocredit_h4", "magnitude_nocredit_h4",
    "prob_nocredit_h12", "magnitude_nocredit_h12",
]
# Which column defines each model's latest available quarter.
RISK_MODEL_LATEST_COLUMN = {
    "full5": "prob_full5_h4",
    "nocredit": "prob_nocredit_h4",
    "fin2": "prob_fin2_h4",
}

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"

FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"


def fred_csv_text(series_id: str) -> str:
    """Two-column CSV (date, value; '.' = missing) for one FRED series. With FRED_API_KEY set it comes from the keyed API, because
    the no-key fredgraph.csv endpoint has answered HTTP 403 to GitHub's runners since Dec 2026; without a key, or if the API
    fails, it comes from fredgraph.csv. Messages never include the API URL, which holds the key."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        try:
            r = requests.get(FRED_API_URL, params=dict(series_id=series_id, api_key=key, file_type="json"), timeout=60)
            r.raise_for_status()
            return f"date,{series_id}\n" + "".join(f"{o['date']},{o['value']}\n" for o in r.json()["observations"])
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            print(f"FRED API failed for {series_id} ({code or type(e).__name__}); trying fredgraph.csv", file=sys.stderr)
    resp = requests.get(FRED_CSV_URL.format(series_id=series_id), timeout=30)
    resp.raise_for_status()
    return resp.text


def latest_cbo_file() -> Path:
    candidates = sorted(glob.glob(str(DATA_DIR / "*_cbo_gap.csv")))
    if not candidates:
        raise SystemExit("No CBO gap data found -- run 00_fetch_cbo_gap.py first")
    return Path(candidates[-1])


def latest_cbo_meta(cbo_path: Path) -> dict:
    meta_path = cbo_path.with_name(cbo_path.stem + "_meta.json")
    if not meta_path.exists():
        raise SystemExit(
            f"{meta_path} not found -- run 00_fetch_cbo_gap.py (current version writes "
            f"it alongside the data; re-fetch if this file predates that check)."
        )
    return json.loads(meta_path.read_text())


def read_cbo(path: Path) -> dict:
    with open(path) as f:
        return {row["date"]: float(row["cbo_gap"]) for row in csv.DictReader(f)}


def read_edo(path: Path):
    """EDO output uses YYYYQN date labels; convert to YYYY-MM-DD (quarter start)."""
    out = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            y, q = row["date"][:4], row["date"][5]
            month = {"1": "01", "2": "04", "3": "07", "4": "10"}[q]
            out[f"{y}-{month}-01"] = (float(row["GAP"]), float(row["PFGAP"]))
    return out


def read_rstar(path: Path) -> dict:
    """rstar output uses YYYYQN date labels; convert to YYYY-MM-DD (quarter
    start). Uses the smoothed (two-sided) output gap, matching EDO's choice,
    plus its +-2 std dev uncertainty band (filtering/smoothing uncertainty
    conditional on the point-estimated parameters -- see rstar/README.md
    "Uncertainty").
    """
    out = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            y, q = row["date"][:4], row["date"][5]
            month = {"1": "01", "2": "04", "3": "07", "4": "10"}[q]
            out[f"{y}-{month}-01"] = (
                float(row["output_gap_2side"]),
                float(row["output_gap_2side_lower"]),
                float(row["output_gap_2side_upper"]),
            )
    return out


def quarter_to_date(label: str) -> str:
    """YYYYQN -> YYYY-MM-DD (quarter start)."""
    month = {"1": "01", "2": "04", "3": "07", "4": "10"}[label[5]]
    return f"{label[:4]}-{month}-01"


def read_risk(path: Path) -> dict:
    """Unemployment-risk output uses YYYYQN date labels; convert to
    YYYY-MM-DD (quarter start). Values are floats or blank (missing --
    e.g. the full5 model needs BIS credit/GDP data, which lags a few
    quarters behind the other series; see unemployment_risk/README.md)."""
    out = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            out[quarter_to_date(row["date"])] = {
                col: (float(row[col]) if row[col] != "" else None)
                for col in RISK_COLUMNS
            }
    return out


def fetch_recessions() -> list[list[str]]:
    """NBER recession dates from FRED's USREC (monthly 0/1 indicator, 1 for
    each month NBER has dated as within a recession). Returns contiguous
    [start, end] date pairs (YYYY-MM-01) for chart shading -- pulled live
    rather than hardcoded so a newly NBER-dated recession shows up
    automatically on the next rebuild."""
    reader = csv.reader(io.StringIO(fred_csv_text("USREC")))
    next(reader)
    rows = [(r[0], r[1]) for r in reader if len(r) == 2 and r[1] not in (".", "")]

    bands = []
    start = None
    prev_d = None
    for d, v in rows:
        if v == "1" and start is None:
            start = d
        elif v != "1" and start is not None:
            bands.append([start, prev_d])
            start = None
        prev_d = d
    if start is not None:
        bands.append([start, prev_d])
    return bands


def unemployment_outlook(pdfs: dict, monthly: list[tuple[str, float]]) -> dict:
    """The distributions restated as unemployment-rate LEVELS: the model's starting quarterly-average rate plus each percentile of
    the change, percentiles sorted as they are for the fitted density. monthly: (date, UNRATE) pairs, oldest first."""
    rows = []
    for label, h in pdfs.items():
        for model, m in h["models"].items():
            q = pd.Period(m["quarter"], freq="Q")
            changes = sorted(m["quantiles"])
            rows.append({
                "model": model,
                "horizon": label,
                "start_date": quarter_to_date(m["quarter"]),
                "start_rate": round(m["start_rate"], 2),
                "months_in_start": sum(pd.Period(d[:7], freq="M").asfreq("Q") == q for d, _ in monthly),
                "target_date": quarter_to_date(str(q + risk_variants.HORIZONS[label])),
                "changes": [round(v, 4) for v in changes],
                "levels": [round(m["start_rate"] + v, 4) for v in changes],
            })
    return {"latest": {"date": monthly[-1][0], "value": monthly[-1][1]},
            "previous": {"date": monthly[-2][0], "value": monthly[-2][1]}, "rows": rows}


def last_q4_rate(monthly: list[tuple[str, float]]) -> dict | None:
    """Average of the published months of the latest complete fourth quarter (one with December published)."""
    decembers = [d[:4] for d, _ in monthly if d[5:7] == "12"]
    if not decembers:
        return None
    year = decembers[-1]
    values = [v for d, v in monthly if d[:4] == year and d[5:7] in ("10", "11", "12")]
    return {"year": int(year), "value": sum(values) / len(values), "months": len(values)}


def fetch_unemployment() -> list[tuple[str, float]]:
    reader = csv.reader(io.StringIO(fred_csv_text("UNRATE")))
    next(reader)
    return [(r[0], float(r[1])) for r in reader if len(r) == 2 and r[1] not in (".", "")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cbo-file", default=None, help="defaults to the latest data/*_cbo_gap.csv")
    ap.add_argument("--edo-file", default=str(EDO_DEFAULT))
    ap.add_argument("--rstar-file", default=str(RSTAR_DEFAULT))
    ap.add_argument("--risk-file", default=str(RISK_DEFAULT))
    ap.add_argument("--risk-observables", default=str(RISK_OBS_DEFAULT),
                    help="unemployment_risk's data/observables.csv (for the no-credit variant and fitted distributions)")
    args = ap.parse_args()

    cbo_path = Path(args.cbo_file) if args.cbo_file else latest_cbo_file()
    edo_path = Path(args.edo_file)
    if not edo_path.exists():
        raise SystemExit(f"{edo_path} not found -- run the EDO pipeline first (see output_gap/edo/README.md)")
    rstar_path = Path(args.rstar_file)
    if not rstar_path.exists():
        raise SystemExit(f"{rstar_path} not found -- run the rstar pipeline first (see output_gap/rstar/README.md)")
    risk_path = Path(args.risk_file)
    if not risk_path.exists():
        raise SystemExit(f"{risk_path} not found -- run the unemployment_risk pipeline first "
                          f"(see output_gap/unemployment_risk/README.md)")

    risk_obs_path = Path(args.risk_observables)
    if not risk_obs_path.exists():
        raise SystemExit(f"{risk_obs_path} not found -- run the unemployment_risk pipeline first "
                          f"(see output_gap/unemployment_risk/README.md)")

    cbo = read_cbo(cbo_path)
    cbo_meta = latest_cbo_meta(cbo_path)
    edo = read_edo(edo_path)
    rstar = read_rstar(rstar_path)
    risk = read_risk(risk_path)

    variants = risk_variants.build(risk_obs_path)
    upstream_by_quarter = {
        f"{d[:4]}Q{(int(d[5:7]) - 1) // 3 + 1}": v for d, v in risk.items()
    }
    for problem in risk_variants.check_full5_matches(variants["full5_q80"], upstream_by_quarter):
        print(f"WARNING: mirrored Full Model fit disagrees with upstream -- {problem}")
    for d in risk:
        risk[d].update({c: None for c in NOCREDIT_COLUMNS})
    for q, vals in variants["series"].items():
        d = quarter_to_date(q)
        risk.setdefault(d, {c: None for c in RISK_COLUMNS + NOCREDIT_COLUMNS}).update(vals)

    dates = sorted(set(cbo) & set(edo) & set(rstar))
    if not dates:
        raise SystemExit("No overlapping dates across CBO, EDO, and rstar series")

    risk_dates = sorted(risk)
    risk_as_of = max(
        d for d in risk_dates if any(risk[d][c] is not None for c in RISK_COLUMNS + NOCREDIT_COLUMNS)
    )
    risk_latest_by_model = {
        model: max(d for d in risk_dates if risk[d][col] is not None)
        for model, col in RISK_MODEL_LATEST_COLUMN.items()
    }
    risk_pdfs = {
        label: {
            "x": [round(v, 4) for v in h["x"]],
            "quantile_levels": risk_variants.PDF_QUANTILES,
            "sample": [quarter_to_date(q) for q in h["sample"]],
            "threshold": round(h["threshold"], 4),
            "unconditional": {
                "quantiles": [round(v, 4) for v in h["unconditional"]["quantiles"]],
                "pdf": [round(v, 5) for v in h["unconditional"]["pdf"]],
            },
            "models": {
                model: {
                    "date": quarter_to_date(m["quarter"]),
                    "quantiles": [round(v, 4) for v in m["quantiles"]],
                    "pdf": [round(v, 5) for v in m["pdf"]],
                }
                for model, m in h["models"].items()
            },
        }
        for label, h in variants["pdfs"].items()
    }

    recessions = fetch_recessions()
    monthly_unrate = fetch_unemployment()

    payload = {
        "run_date": f"{date.today():%Y%m%d}",
        "as_of": dates[-1],
        "dates": dates,
        "cbo": [round(cbo[d], 4) for d in dates],
        "bn": [round(edo[d][0], 4) for d in dates],
        "pf": [round(edo[d][1], 4) for d in dates],
        "uc": [round(rstar[d][0], 4) for d in dates],
        "uc_lower": [round(rstar[d][1], 4) for d in dates],
        "uc_upper": [round(rstar[d][2], 4) for d in dates],
        "cbo_reference_year_mismatch": cbo_meta["reference_year_mismatch"],
        "cbo_gdpc1_reference_year": cbo_meta["gdpc1_reference_year"],
        "cbo_gdppot_reference_year": cbo_meta["gdppot_reference_year"],
        "recessions": recessions,
        "risk_dates": risk_dates,
        "risk_as_of": risk_as_of,
        **{
            f"risk_{col}": [
                (round(risk[d][col], 4) if risk[d][col] is not None else None)
                for d in risk_dates
            ]
            for col in RISK_COLUMNS + NOCREDIT_COLUMNS
        },
        "risk_latest_by_model": risk_latest_by_model,
        "risk_pdfs": risk_pdfs,
        "risk_outlook": unemployment_outlook(variants["pdfs"], monthly_unrate),
        # for the home page's calendar-year tables: this year and the two after, so they survive the turn of the year
        "year_end_unrate": risk_variants.year_end_medians(risk_obs_path, range(date.today().year, date.today().year + 3)),
        "last_q4_unrate": last_q4_rate(monthly_unrate),
    }

    template = (SCRIPT_DIR / "dashboard_template.html").read_text()
    if "__DATA_JSON__" not in template:
        raise ValueError("dashboard_template.html is missing the __DATA_JSON__ placeholder")
    html = template.replace("__DATA_JSON__", json.dumps(payload, separators=(",", ":")))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUT_DIR / f"{payload['run_date']}_dashboard.html"
    out_path.write_text(html)
    print(f"Wrote {out_path} ({len(html)} bytes, {len(dates)} quarters, as of {payload['as_of']})")

    PAGES_OUT.parent.mkdir(parents=True, exist_ok=True)
    PAGES_OUT.write_text(html)
    print(f"Wrote {PAGES_OUT} (stable copy)")


if __name__ == "__main__":
    main()

"""
Cloud runner for the phone app: runs intraday_filter.py's scan and writes site/data/latest.json.
Used by .github/workflows/scan.yml (every ~10 min 9:35-11:35 IST, 7 PM, and "Scan now").

  python cloud_scan.py --mode auto|live|watchlist

auto = LIVE from 9:20 AM to 3:30 PM IST on weekdays, otherwise WATCHLIST.
If a scan fails, the last good result is kept (fetched from the live site) with an error note,
so the app never goes blank and never shows old data without saying so.
Educational tool, not investment advice.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import traceback
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

import intraday_filter as F

HERE = Path(__file__).resolve().parent
OUT = HERE / "site" / "data" / "latest.json"
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")


def clean(v):
    """JSON-safe values (NaN -> None, numpy -> python)."""
    if isinstance(v, (np.floating, float)):
        return None if (v != v or math.isinf(v)) else round(float(v), 2)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if isinstance(v, pd.Timestamp):
        return v.isoformat()
    return v


def rows_json(df: pd.DataFrame, mode: str) -> list[dict]:
    out = []
    for _, r in df.iterrows():
        d = {k: clean(v) for k, v in r.items()}
        sym = str(r["Symbol"])
        d["chart"] = F.chart_url(sym)
        d["tv"] = f"https://www.tradingview.com/chart/?symbol=NSE:{sym}"
        if mode == "live":
            o = F.kite_orders(r)
            if o:
                d["kite_entry"], d["kite_sl"] = o
        out.append(d)
    return out


def previous() -> dict | None:
    if not SITE_URL:
        return None
    try:
        req = urllib.request.Request(f"{SITE_URL}/data/latest.json?t={pd.Timestamp.now().value}",
                                     headers={"User-Agent": "Mozilla/5.0"})
        return json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["auto", "live", "watchlist"], default="auto")
    args = ap.parse_args()
    mode = F.pick_mode() if args.mode == "auto" else args.mode
    now = F.now_ist()
    F.log(f"Cloud scan: {mode.upper()}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    F.load_kite()
    # NSE often blocks cloud servers: give up on bhavcopy after 3 misses in a row (watchlist then uses Yahoo only)
    orig, miss = F.fetch_bhav, {"n": 0}

    def fast_bhav(day):
        if miss["n"] >= 3:
            return None
        res = orig(day)
        miss["n"] = miss["n"] + 1 if res is None else 0
        return res
    F.fetch_bhav = fast_bhav
    # a Yahoo outage must show as an error, not as "no stocks passed the filters"
    orig_dl = F.download

    def checked_download(tickers, *a, **k):
        got = orig_dl(tickers, *a, **k)
        if len(tickers) > 5 and len(got) < max(3, len(tickers) // 10):
            raise RuntimeError(f"Yahoo returned data for only {len(got)} of {len(tickers)} symbols - try again in a few minutes")
        return got
    F.download = checked_download
    try:
        tickers = [s + ".NS" for s in F.load_universe()]
        df, ctx = F.run_live(tickers) if mode == "live" else F.run_watchlist(tickers)
        if mode == "live" and ctx.get("data_day") is not None and ctx["data_day"] != now.tz_localize(None).normalize():
            ctx["note"] = "Market closed today (holiday or weekend) - showing the last trading day."
        payload = {
            "ok": True, "mode": mode, "generated": now.isoformat(),
            "generated_text": now.strftime("%d-%m-%Y %H:%M IST"),
            "ctx": {k: clean(v) for k, v in ctx.items() if k != "data_day"},
            "settings": {k: F.CFG[k] for k in ("capital", "risk_per_trade", "daily_max_loss", "max_trades_per_day",
                                               "reward_risk", "max_stop_pct", "max_or_range_pct")},
            "rows": rows_json(df, mode),
        }
        F.log(f"{len(payload['rows'])} rows")
    except Exception:  # noqa: BLE001
        err = traceback.format_exc()
        F.log("Scan FAILED:\n" + err)
        payload = previous() or {"ok": False, "mode": mode, "rows": [], "ctx": {}, "settings": {}}
        payload.update({"ok": False, "error": err.strip().splitlines()[-1][:300],
                        "error_time": now.strftime("%d-%m-%Y %H:%M IST"), "error_at": now.isoformat()})
    OUT.write_text(json.dumps(payload, default=str, separators=(",", ":")), encoding="utf-8")
    F.log(f"Wrote {OUT}")


if __name__ == "__main__":
    main()

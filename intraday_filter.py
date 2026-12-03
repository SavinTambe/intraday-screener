"""
NSE Intraday Stock Filter  -  capital Rs 5,000 (no leverage), max loss Rs 500/day
==================================================================================
Two modes (picked automatically by IST time, or force with --mode):

  watchlist : before 9:15 AM / after 3:30 PM. Uses daily candles. Builds a
              ranked list of "stocks likely to move tomorrow" from Nifty 500.
  live      : 9:15 AM - 3:30 PM. Uses today's 5-minute candles. Shows which
              stocks are actually in play right now, with the 15-min opening
              range, VWAP, relative volume and ready-made ORB levels + quantity
              sized for Rs 5,000 capital.

Run:   python intraday_filter.py              (auto mode)
       python intraday_filter.py --mode live
       python intraday_filter.py --mode watchlist --no-open
       python intraday_filter.py --mode watchlist --email      (also emails it)
       python intraday_filter.py --test-email                  (checks email setup)
  --scheduled is used by Windows Task Scheduler: logs to logs\\intraday.log,
  skips market holidays, never sends stale data, emails a FAILED alert on errors.

Output (same folder): "Intraday Filter.html", intraday_filter.csv,
                      reports\\intraday\\intraday_<mode>_DD-MM-YYYY_HHMM.html

Data: evening = NSE bhavcopy (official close, volume, delivery %) + Yahoo history
      morning = Yahoo Finance 5-minute candles (free; can lag a few minutes).
Educational tool, not investment advice. You place every order yourself.
"""
from __future__ import annotations

import argparse
import configparser
import html as htmlmod
import json
import io
import math
import smtplib
import sys
import traceback
import urllib.error
import urllib.request
import webbrowser
from datetime import time as dtime
from email.message import EmailMessage
from pathlib import Path

import numpy as np
import pandas as pd

try:
    import yfinance as yf
except ImportError:  # pragma: no cover
    sys.exit("yfinance missing. Install with:  py -m pip install yfinance")

# --------------------------------------------------------------------------
# SETTINGS  (edit here)
# --------------------------------------------------------------------------
CFG = {
    # money management
    "capital": 5000,            # max value of ONE position (no leverage)
    "risk_per_trade": 125,      # Rs - max loss allowed on one trade
    "daily_max_loss": 500,      # Rs - stop trading for the day once hit
    "max_trades_per_day": 3,
    # universe filters
    "price_min": 100,
    "price_max": 1500,          # Rs 5,000 must buy >= 3 shares
    "min_turnover_cr": 50,      # 20-day avg traded value, Rs crore
    "min_avg_volume": 500_000,  # 20-day avg shares/day
    "atr_pct_min": 1.5,         # ATR(14) as % of price
    "atr_pct_max": 5.0,
    # live filters
    "live_min_move_pct": 1.0,   # |change from prev close|
    "live_min_rvol": 1.5,       # volume pace vs normal for this time of day
    "orb_minutes": 15,          # opening range 9:15-9:30
    "max_stop_pct": 1.2,        # stop never wider than this % of entry
    "max_or_range_pct": 2.5,    # skip ORB if opening range is wider
    "reward_risk": 2.0,         # target = 2R
    "buffer_pct": 0.05,         # entry trigger buffer above/below OR
    "pullback_buffer_pct": 0.10,  # VWAP pullback: entry this % beyond VWAP (bounce confirmed)
    "pullback_stop_pct": 0.50,    # VWAP pullback: stop this % on the other side of VWAP
    "top_n": 20,
    # delivery (evening scan, from NSE bhavcopy)
    "high_deliv_ratio": 1.5,    # Deliv% >= 1.5x its 20-day average -> "High delivery"
    "low_deliv_ratio": 0.6,     # Deliv% <= 0.6x average on a high-volume day -> "Low delivery"
    "bhav_history_days": 21,    # bhavcopy files kept for the 20-day delivery average
    # schedule guard: a late morning run (PC was off) is skipped after this time
    "live_latest_run": dtime(11, 30),
    "email_rows": 10,           # rows shown in the email body
}

IST = "Asia/Kolkata"
HERE = Path(__file__).resolve().parent
UNIVERSE_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
UNIVERSE_CACHE = HERE / "nifty500_list.csv"
BHAV_URL = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d}.csv"
BHAV_DIR = HERE / "bhavcopy"
EMAIL_INI = HERE / "email_config.ini"
LOG_DIR = HERE / "logs"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "text/csv,text/plain,*/*",
    "Referer": "https://www.nseindia.com/",
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Zerodha Kite links: chart link per symbol + pre-filled order window (Kite Publisher)
# --------------------------------------------------------------------------
KITE_INI = HERE / "kite_config.ini"
KITE_INSTR = HERE / "kite_instruments_NSE.csv"
KITE_INI_TEMPLATE = """; Zerodha Kite settings for intraday_filter.py
; api_key = the API key of a Kite Publisher (or Kite Connect Personal) app from
;           https://developers.kite.trade  -> Create new app. Only the api_key goes here,
;           NEVER the api_secret. Leave empty to show chart links only (no order buttons).
[kite]
api_key =
"""
KITE = {"api_key": "", "tokens": {}}


def load_kite() -> None:
    """Read api_key and NSE instrument tokens (for Kite chart links). Never raises."""
    try:
        if not KITE_INI.exists():
            KITE_INI.write_text(KITE_INI_TEMPLATE, encoding="utf-8")
        cp = configparser.ConfigParser()
        cp.read(KITE_INI, encoding="utf-8")
        KITE["api_key"] = cp.get("kite", "api_key", fallback="").strip()
    except Exception:  # noqa: BLE001
        KITE["api_key"] = ""
    try:
        fresh = KITE_INSTR.exists() and pd.Timestamp(KITE_INSTR.stat().st_mtime, unit="s").date() == pd.Timestamp.now().date()
        if not fresh:
            req = urllib.request.Request("https://api.kite.trade/instruments/NSE", headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=30).read()
            if b"instrument_token" in raw[:200]:
                KITE_INSTR.write_bytes(raw)
        if KITE_INSTR.exists():
            ins = pd.read_csv(KITE_INSTR, usecols=["instrument_token", "tradingsymbol", "segment", "instrument_type"])
            ins = ins[(ins["segment"] == "NSE") & (ins["instrument_type"] == "EQ")]
            KITE["tokens"] = dict(zip(ins["tradingsymbol"], ins["instrument_token"]))
    except Exception:  # noqa: BLE001
        pass  # chart links fall back to TradingView


def chart_url(sym: str) -> str:
    tok = KITE["tokens"].get(sym)
    if tok:
        return f"https://kite.zerodha.com/chart/web/ciq/NSE/{sym}/{int(tok)}"
    return f"https://www.tradingview.com/chart/?symbol=NSE:{sym}"


def kite_orders(r) -> tuple[dict, dict] | None:
    """Entry and stop-loss (SL-M) orders. Breakout rows: stop-limit at Entry, max 0.5% past it (no-chase rule).
    Pullback rows: LIMIT at Entry (fills only if price comes back to it)."""
    try:
        bias, entry, stop, qty = r.get("Bias"), float(r.get("Entry")), float(r.get("Stop")), int(r.get("Qty"))
    except (TypeError, ValueError):
        return None
    act = str(r.get("Action", ""))
    if bias not in ("LONG", "SHORT") or qty < 1 or entry != entry or stop != stop or act.startswith(("SKIP", "WAIT -")):
        return None
    buy = bias == "LONG"
    base = {"variety": "regular", "tradingsymbol": str(r["Symbol"]), "exchange": "NSE", "product": "MIS",
            "quantity": qty, "readonly": False}
    if str(r.get("Setup", "")) == "VWAP pullback" or act.startswith("WAIT for pullback"):
        # price is usually still beyond Entry here: a stop order would fill at once (= chasing).
        # A LIMIT at Entry only fills if price really comes back to the level.
        entry_o = {**base, "transaction_type": "BUY" if buy else "SELL", "order_type": "LIMIT", "price": entry}
    else:
        entry_o = {**base, "transaction_type": "BUY" if buy else "SELL", "order_type": "SL",
                   "trigger_price": entry, "price": tick(entry * (1.005 if buy else 0.995))}
    stop_o = {**base, "transaction_type": "SELL" if buy else "BUY", "order_type": "SL-M", "trigger_price": stop}
    return entry_o, stop_o


def kite_cell(r) -> str:
    o = kite_orders(r)
    if o is None:
        return '<td class="l" data-v="">-</td>'
    if not KITE["api_key"]:
        return ('<td class="l" data-v=""><span class="muted" title="Add your Kite api_key in kite_config.ini '
                'to get pre-filled order buttons">set up Kite</span></td>')
    e = htmlmod.escape(json.dumps([o[0]]), quote=True)
    st = htmlmod.escape(json.dumps([o[1]]), quote=True)
    side = "BUY" if o[0]["transaction_type"] == "BUY" else "SELL"
    label = f"{side} LIMIT" if o[0]["order_type"] == "LIMIT" else side
    return (f'<td class="l" data-v=""><button class="kb {side}" data-b="{e}" onclick="kite(this)" '
            f'title="Opens Kite with this entry order filled in - you review and place it">{label}</button> '
            f'<button class="kb sl" data-b="{st}" onclick="kite(this)" '
            f'title="Click ONLY after your entry order is filled">SL</button></td>')


def now_ist() -> pd.Timestamp:
    return pd.Timestamp.now(tz=IST)


def to_ist(idx: pd.Index) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(idx)
    if idx.tz is None:
        return idx.tz_localize("UTC").tz_convert(IST)
    return idx.tz_convert(IST)


def plain_dates(idx: pd.Index) -> pd.DatetimeIndex:
    """Daily candles -> tz-naive IST dates (avoids pandas-3 tz comparison errors)."""
    idx = pd.DatetimeIndex(idx)
    if idx.tz is not None:
        idx = idx.tz_convert(IST).tz_localize(None)
    return idx.normalize()


def tick(x: float) -> float:
    """Round to NSE tick size 0.05."""
    return round(round(x / 0.05) * 0.05, 2)


def log(msg: str) -> None:
    print(f"[{now_ist():%H:%M:%S}] {msg}", flush=True)


def load_universe() -> list[str]:
    """Nifty 500 symbols. Downloads fresh list, falls back to cache."""
    try:
        import urllib.request
        req = urllib.request.Request(UNIVERSE_URL, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
        df = pd.read_csv(io.StringIO(raw))
        if "Symbol" in df.columns and len(df) > 400:
            df.to_csv(UNIVERSE_CACHE, index=False)
            log(f"Universe: {len(df)} Nifty 500 stocks (fresh list)")
            return df["Symbol"].astype(str).str.strip().tolist()
    except Exception as e:  # noqa: BLE001
        log(f"Could not download Nifty 500 list ({e.__class__.__name__}); using cache")
    if UNIVERSE_CACHE.exists():
        df = pd.read_csv(UNIVERSE_CACHE)
        return df["Symbol"].astype(str).str.strip().tolist()
    sys.exit("No Nifty 500 list. Download ind_nifty500list.csv from niftyindices.com "
             f"and save it as {UNIVERSE_CACHE.name} next to this script.")


def download(tickers: list[str], period: str, interval: str, chunk: int = 100) -> dict[str, pd.DataFrame]:
    """Download OHLCV for many tickers; returns {ticker: DataFrame}."""
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        log(f"  downloading {interval} {i + 1}-{i + len(part)} of {len(tickers)}")
        try:
            df = yf.download(part, period=period, interval=interval, group_by="ticker",
                             auto_adjust=False, threads=True, progress=False, prepost=False)
        except Exception as e:  # noqa: BLE001
            log(f"  chunk failed: {e}")
            continue
        if df is None or df.empty:
            continue
        for t in part:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            sub = sub.dropna(how="all")
            if not sub.empty and {"Open", "High", "Low", "Close", "Volume"} <= set(sub.columns):
                out[t] = sub[["Open", "High", "Low", "Close", "Volume"]].astype(float)
    return out


# --------------------------------------------------------------------------
# NSE bhavcopy (sec_bhavdata_full): official OHLC, volume, delivery %
# --------------------------------------------------------------------------
def parse_bhav(text: str) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(text), skipinitialspace=True)
    df.columns = [c.strip().upper() for c in df.columns]
    for c in df.columns:
        if df[c].dtype == object:
            df[c] = df[c].astype(str).str.strip()
    df = df[df["SERIES"] == "EQ"].copy()
    num = ["OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "PREV_CLOSE",
           "TTL_TRD_QNTY", "TURNOVER_LACS", "DELIV_QTY", "DELIV_PER"]
    for c in num:
        df[c] = pd.to_numeric(df[c].replace({"-": None, "": None}), errors="coerce")
    df["DATE"] = pd.to_datetime(df["DATE1"], format="%d-%b-%Y", errors="coerce")
    return df.set_index("SYMBOL")


def fetch_bhav(day: pd.Timestamp) -> pd.DataFrame | None:
    """One day's bhavcopy; cached in .\\bhavcopy. None if not published (holiday/not ready)."""
    BHAV_DIR.mkdir(exist_ok=True)
    name = f"sec_bhavdata_full_{day:%d%m%Y}.csv"
    cache = BHAV_DIR / name
    if cache.exists() and cache.stat().st_size > 1000:
        return parse_bhav(cache.read_text(encoding="utf-8", errors="ignore"))
    req = urllib.request.Request(BHAV_URL.format(d=f"{day:%d%m%Y}"), headers=HTTP_HEADERS)
    for attempt in range(2):
        try:
            raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "ignore")
            if "SYMBOL" not in raw[:200]:
                return None
            cache.write_text(raw, encoding="utf-8")
            return parse_bhav(raw)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:  # noqa: BLE001
            pass
    return None


def load_bhav_history() -> list[pd.DataFrame]:
    """Most recent bhavcopies, newest first (walks back over holidays)."""
    out = []
    day = now_ist().tz_localize(None).normalize()
    for _ in range(45):
        if day.weekday() < 5:
            df = fetch_bhav(day)
            if df is not None and not df.empty:
                out.append(df)
                if len(out) >= CFG["bhav_history_days"]:
                    break
        day -= pd.Timedelta(days=1)
    if out:
        log(f"Bhavcopy: {len(out)} days loaded, latest {out[0]['DATE'].iloc[0]:%d-%m-%Y}")
    else:
        log("Bhavcopy: none downloaded (NSE site unreachable?) - Yahoo only, no delivery data")
    return out


def apply_bhav(daily: dict[str, pd.DataFrame], bhav: pd.DataFrame) -> int:
    """Replace/append each stock's latest daily candle with official bhavcopy values."""
    bdate = bhav["DATE"].iloc[0].normalize()
    n = 0
    for t, d in daily.items():
        sym = t.replace(".NS", "")
        if sym not in bhav.index:
            continue
        r = bhav.loc[sym]
        if isinstance(r, pd.DataFrame):
            r = r.iloc[0]
        if not (r["CLOSE_PRICE"] > 0):
            continue
        d = d.copy()
        d.index = plain_dates(d.index)
        d = d[~d.index.duplicated(keep="last")]
        d.loc[bdate, ["Open", "High", "Low", "Close", "Volume"]] = [
            r["OPEN_PRICE"], r["HIGH_PRICE"], r["LOW_PRICE"], r["CLOSE_PRICE"], r["TTL_TRD_QNTY"]]
        daily[t] = d.sort_index()
        n += 1
    return n


def delivery_table(hist: list[pd.DataFrame]) -> pd.DataFrame:
    """Latest Deliv% and its average over the previous days, per symbol."""
    if not hist:
        return pd.DataFrame()
    latest = hist[0]["DELIV_PER"]
    prev = pd.concat([h["DELIV_PER"] for h in hist[1:]], axis=1) if len(hist) > 1 else None
    avg = prev.mean(axis=1) if prev is not None else pd.Series(dtype=float)
    out = pd.DataFrame({"Deliv%": latest})
    out["DelivAvg%"] = avg.reindex(out.index)
    out["DelivX"] = out["Deliv%"] / out["DelivAvg%"]
    return out


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


# --------------------------------------------------------------------------
# daily metrics (used by both modes)
# --------------------------------------------------------------------------
def daily_metrics(daily: dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    last_dates = {t: plain_dates(d.index)[-1] for t, d in daily.items() if len(d) > 30}
    if not last_dates:
        return pd.DataFrame()
    latest = max(last_dates.values())
    for t, d in daily.items():
        if len(d) < 30 or last_dates[t] != latest:
            continue  # missing latest candle -> drop (stale)
        d = d.copy()
        d.index = plain_dates(d.index)
        c, h, l, v = d["Close"], d["High"], d["Low"], d["Volume"]
        close = c.iloc[-1]
        a = atr(d).iloc[-1]
        vol20 = v.iloc[-21:-1].mean()
        turnover20 = (c * v).iloc[-20:].mean() / 1e7  # Rs crore
        ema20 = c.ewm(span=20, adjust=False).mean().iloc[-1]
        rng = h - l
        tags = []
        rvol1 = v.iloc[-1] / vol20 if vol20 else np.nan
        chg1 = (close / c.iloc[-2] - 1) * 100
        if rvol1 >= 1.5:
            tags.append("High volume")
        if rng.iloc[-1] == rng.iloc[-7:].min():
            tags.append("NR7")
        if h.iloc[-1] <= h.iloc[-2] and l.iloc[-1] >= l.iloc[-2]:
            tags.append("Inside day")
        if close >= c.iloc[-21:-1].max():
            tags.append("20D high close")
        if close <= c.iloc[-21:-1].min():
            tags.append("20D low close")
        if abs(chg1) >= 3:
            tags.append(f"Big move {chg1:+.1f}%")
        rows.append({
            "Ticker": t, "Symbol": t.replace(".NS", ""), "Date": latest.strftime("%d-%m-%Y"),
            "Close": round(close, 2), "Chg%": round(chg1, 2),
            "ATR%": round(a / close * 100, 2), "ATR": round(a, 2),
            "AvgVol20": int(vol20) if vol20 == vol20 else 0,
            "Turnover20Cr": round(turnover20, 1), "RVOL(1D)": round(rvol1, 2),
            "Trend": "Above 20-EMA" if close > ema20 else "Below 20-EMA",
            "PrevHigh": round(h.iloc[-1], 2), "PrevLow": round(l.iloc[-1], 2),
            "Tags": ", ".join(tags),
        })
    return pd.DataFrame(rows)


def base_filter(m: pd.DataFrame) -> pd.DataFrame:
    if m.empty:
        return m
    q = ((m["Close"].between(CFG["price_min"], CFG["price_max"]))
         & (m["Turnover20Cr"] >= CFG["min_turnover_cr"])
         & (m["AvgVol20"] >= CFG["min_avg_volume"])
         & (m["ATR%"].between(CFG["atr_pct_min"], CFG["atr_pct_max"])))
    return m[q].copy()


# --------------------------------------------------------------------------
# WATCHLIST mode
# --------------------------------------------------------------------------
def run_watchlist(tickers: list[str]) -> tuple[pd.DataFrame, dict]:
    daily = download(tickers, "6mo", "1d")
    hist = load_bhav_history()
    ctx: dict = {"bhav": "not available"}
    if hist:
        bdate = hist[0]["DATE"].iloc[0]
        n = apply_bhav(daily, hist[0])
        ctx["bhav"] = f"{bdate:%d-%m-%Y}"
        log(f"Official NSE close/volume applied to {n} stocks")
    m = base_filter(daily_metrics(daily))
    if m.empty:
        return m, ctx
    ctx["data_date"] = m["Date"].iloc[0]
    # delivery: only meaningful if bhavcopy date == the data date we are scoring
    dv = delivery_table(hist)
    if not dv.empty and ctx["bhav"] == ctx["data_date"]:
        m = m.join(dv, on="Symbol")
    else:
        m["Deliv%"] = np.nan
        m["DelivAvg%"] = np.nan
        m["DelivX"] = np.nan
        if hist:
            ctx["bhav"] += " (older than price data - delivery skipped)"

    def deliv_tag(r):
        x = r["DelivX"]
        if not x == x:
            return r["Tags"]
        extra = ""
        if x >= CFG["high_deliv_ratio"] and r["RVOL(1D)"] >= 1.5:
            extra = "High delivery"
        elif x <= CFG["low_deliv_ratio"] and r["RVOL(1D)"] >= 1.5:
            extra = "Low delivery"
        return ", ".join([s for s in [r["Tags"], extra] if s])
    m["Tags"] = m.apply(deliv_tag, axis=1)

    # "in play tomorrow" score: volatility sweet spot + volume + setup tags + delivery
    atr_score = (1 - (m["ATR%"] - 3.0).abs() / 2.0).clip(0, 1) * 35       # best near 3%
    vol_score = (m["RVOL(1D)"] / 3).clip(0, 1) * 35
    tag_score = m["Tags"].apply(
        lambda s: min(len([x for x in s.split(", ") if x and "delivery" not in x]), 3)) * 10
    deliv_score = m["Tags"].apply(lambda s: 15 if "High delivery" in s else -10 if "Low delivery" in s else 0)
    m["Score"] = (atr_score + vol_score + tag_score + deliv_score).round(0).astype(int)
    m["Long above"] = m["PrevHigh"].apply(lambda x: tick(x * (1 + CFG["buffer_pct"] / 100)))
    m["Short below"] = m["PrevLow"].apply(lambda x: tick(x * (1 - CFG["buffer_pct"] / 100)))
    m["Max qty"] = (CFG["capital"] // m["Close"]).astype(int)
    m["Deliv%"] = m["Deliv%"].round(1)
    m["DelivAvg%"] = m["DelivAvg%"].round(1)
    m = m.sort_values("Score", ascending=False).head(CFG["top_n"]).reset_index(drop=True)
    m.insert(0, "Rank", range(1, len(m) + 1))
    cols = ["Rank", "Symbol", "Close", "Chg%", "ATR%", "RVOL(1D)", "Deliv%", "DelivAvg%",
            "Turnover20Cr", "Trend", "Long above", "Short below", "Max qty", "Score", "Tags"]
    return m[cols], ctx


# --------------------------------------------------------------------------
# LIVE mode
# --------------------------------------------------------------------------
def size_levels(side: str, entry: float, stop: float) -> dict:
    """Target (2R) and quantity sized to capital & risk for a given entry/stop."""
    rps = entry - stop if side == "LONG" else stop - entry
    if rps <= 0:
        return {}
    target = tick(entry + CFG["reward_risk"] * rps) if side == "LONG" else tick(entry - CFG["reward_risk"] * rps)
    qty = int(min(CFG["capital"] // entry, CFG["risk_per_trade"] // rps))
    return {"Entry": entry, "Stop": stop, "Target": target, "Qty": qty,
            "Risk Rs": round(qty * rps, 0), "Reward Rs": round(qty * rps * CFG["reward_risk"], 0)}


def orb_levels(side: str, or_high: float, or_low: float) -> dict:
    """Opening-range breakout: enter just beyond the 9:15-9:30 range, stop at the other side (max 1.2%)."""
    b = CFG["buffer_pct"] / 100
    if side == "LONG":
        entry = tick(or_high * (1 + b))
        stop = tick(max(or_low, entry * (1 - CFG["max_stop_pct"] / 100)))
    else:
        entry = tick(or_low * (1 - b))
        stop = tick(min(or_high, entry * (1 + CFG["max_stop_pct"] / 100)))
    return size_levels(side, entry, stop)


def pullback_levels(side: str, vwap: float) -> dict:
    """VWAP pullback: enter when price comes back to VWAP and bounces; stop just beyond VWAP."""
    b, st = CFG["pullback_buffer_pct"] / 100, CFG["pullback_stop_pct"] / 100
    if side == "LONG":
        entry, stop = tick(vwap * (1 + b)), tick(vwap * (1 - st))
    else:
        entry, stop = tick(vwap * (1 - b)), tick(vwap * (1 + st))
    return size_levels(side, entry, stop)


def intraday_frame(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.index = to_ist(df.index)
    df = df[(df.index.time >= dtime(9, 15)) & (df.index.time < dtime(15, 30))]
    df["d"] = df.index.tz_localize(None).normalize()
    df["tod"] = df.index.hour * 60 + df.index.minute
    return df


def run_live(tickers: list[str]) -> tuple[pd.DataFrame, dict]:
    # 1) daily filter first to shrink the list
    daily = download(tickers, "6mo", "1d")
    dm = daily_metrics(daily)
    base = base_filter(dm)
    log(f"Liquid & tradeable after daily filter: {len(base)}")
    if base.empty:
        return base, {}
    # 2) 5-minute data for those + Nifty
    five = download(base["Ticker"].tolist() + ["^NSEI"], "10d", "5m", chunk=80)
    ctx = {"market": "Unknown"}
    rows = []
    today = None
    for t, raw in five.items():
        df = intraday_frame(raw)
        if df.empty:
            continue
        today = df["d"].iloc[-1] if today is None else max(today, df["d"].iloc[-1])
    if today is None:
        return pd.DataFrame(), ctx

    def prev_close_of(df):
        prev = df[df["d"] < today]
        return prev["Close"].iloc[-1] if not prev.empty else np.nan

    # Nifty context (index has no volume -> use open & prev close)
    if "^NSEI" in five:
        n = intraday_frame(five["^NSEI"])
        nt = n[n["d"] == today]
        if not nt.empty:
            npc, nlast, nopen = prev_close_of(n), nt["Close"].iloc[-1], nt["Open"].iloc[0]
            nchg = (nlast / npc - 1) * 100
            state = ("Bullish" if nlast > nopen and nchg > 0 else
                     "Bearish" if nlast < nopen and nchg < 0 else "Mixed")
            ctx.update(market=state, nifty=round(nlast, 1), nifty_chg=round(nchg, 2))

    or_end = 9 * 60 + 15 + CFG["orb_minutes"]
    info = base.set_index("Ticker")
    for t, raw in five.items():
        if t == "^NSEI" or t not in info.index:
            continue
        df = intraday_frame(raw)
        td = df[df["d"] == today]
        if td.empty:
            continue
        pc = prev_close_of(df)
        if not pc == pc:
            continue
        last = td["Close"].iloc[-1]
        last_tod = td["tod"].iloc[-1]
        # VWAP
        tp = (td["High"] + td["Low"] + td["Close"]) / 3
        cumv = td["Volume"].cumsum()
        vwap = (tp * td["Volume"]).cumsum().iloc[-1] / cumv.iloc[-1] if cumv.iloc[-1] > 0 else np.nan
        # relative volume pace vs same time of day, previous days
        hist = df[df["d"] < today]
        pace = []
        for _, g in hist.groupby("d"):
            pace.append(g.loc[g["tod"] <= last_tod, "Volume"].sum())
        normal = np.mean(pace[-10:]) if pace else np.nan
        rvol = cumv.iloc[-1] / normal if normal and normal > 0 else np.nan
        # opening range
        orb = td[td["tod"] < or_end]
        # OR is complete once its last 5-min bar exists and the clock is past 9:30
        # (Yahoo often lags one bar, so don't wait for the 9:30 candle itself)
        or_bars = CFG["orb_minutes"] // 5
        or_ready = (len(orb) >= or_bars and (last_tod >= or_end or now_ist().time() >= dtime(9, 30)
                                              or now_ist().normalize().tz_localize(None) > today))
        or_high, or_low = (orb["High"].max(), orb["Low"].min()) if not orb.empty else (np.nan, np.nan)
        or_rng = (or_high / or_low - 1) * 100 if or_low == or_low and or_low > 0 else np.nan
        chg = (last / pc - 1) * 100
        gap = (td["Open"].iloc[0] / pc - 1) * 100
        if last > vwap and chg > 0:
            bias = "LONG"
        elif last < vwap and chg < 0:
            bias = "SHORT"
        else:
            bias = "-"
        if not or_ready:
            status = "OR forming"
        elif last > or_high:
            status = "Above OR high"
        elif last < or_low:
            status = "Below OR low"
        else:
            status = "Inside OR"
        # ---- plain-language action + levels ----
        lv, setup = {}, ""
        verb = "BUY above" if bias == "LONG" else "SELL below"
        if bias == "-":
            action = "-"
        elif not or_ready:
            action = "WAIT - opening range not complete (run again after 9:30)"
        elif or_rng > CFG["max_or_range_pct"]:
            action = f"SKIP - first 15 min range too wide ({or_rng:.1f}%)"
        else:
            lv, setup = orb_levels(bias, or_high, or_low), "ORB"
            ran = bool(lv) and ((bias == "LONG" and last > lv["Entry"] * 1.005) or
                                (bias == "SHORT" and last < lv["Entry"] * 0.995))
            if ran:  # breakout already happened: don't chase, use the VWAP pullback instead
                lv, setup = pullback_levels(bias, vwap), "VWAP pullback"
                action = f"WAIT for pullback to VWAP ~{vwap:.2f}, then {verb} {lv.get('Entry', 0):.2f}"
            else:
                action = f"{verb} {lv.get('Entry', 0):.2f}"
            if not lv:
                action, setup = "SKIP - no clean levels (flat opening range)", ""
            elif lv.get("Qty", 0) < 1:
                action = f"SKIP - 1 share costs more than Rs {CFG['capital']:,}"
        against = ((ctx.get("market") == "Bullish" and bias == "SHORT") or
                   (ctx.get("market") == "Bearish" and bias == "LONG"))
        if against and not action.startswith(("SKIP", "WAIT -")):
            action += " (against Nifty - caution)"
        in_play = abs(chg) >= CFG["live_min_move_pct"] and (rvol or 0) >= CFG["live_min_rvol"] and bias != "-"
        rows.append({
            "Symbol": t.replace(".NS", ""), "Action": action, "LTP": round(last, 2), "Chg%": round(chg, 2),
            "Gap%": round(gap, 2), "RVOL": round(rvol, 2) if rvol == rvol else np.nan,
            "VWAP": round(vwap, 2), "vsVWAP%": round((last / vwap - 1) * 100, 2),
            "ATR%": info.loc[t, "ATR%"], "Turnover20Cr": info.loc[t, "Turnover20Cr"],
            "OR High": round(or_high, 2), "OR Low": round(or_low, 2),
            "OR%": round(or_rng, 2) if or_rng == or_rng else np.nan,
            "Bias": bias, "OR status": status, "Setup": setup, **lv,
            "In play": in_play,
            "Score": round((min(rvol or 0, 5) / 5) * 60 + min(abs(chg), 4) / 4 * 40, 0),
            "Tags": info.loc[t, "Tags"],
        })
    res = pd.DataFrame(rows)
    if res.empty:
        return res, ctx
    ctx["data_day"] = today
    ctx["as_of"] = f"{today:%d-%m-%Y} {int(last_tod) // 60:02d}:{int(last_tod) % 60:02d} IST (last 5-min candle)"
    ctx["scanned"] = len(res)
    ctx["in_play"] = int(res["In play"].sum())
    res = res[res["In play"]].sort_values("Score", ascending=False).head(CFG["top_n"])
    res = res.drop(columns=["In play"]).reset_index(drop=True)
    res.insert(0, "Rank", range(1, len(res) + 1))
    first = ["Rank", "Symbol", "Action", "Entry", "Stop", "Target", "Qty", "Risk Rs", "Reward Rs", "Setup", "LTP", "Chg%"]
    first = [c for c in first if c in res.columns]
    res = res[first + [c for c in res.columns if c not in first]]
    return res, ctx


# --------------------------------------------------------------------------
# HTML output
# --------------------------------------------------------------------------
HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Intraday Filter - __MODE__</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mut:#667085;--line:#e4e7ec;--up:#0f8a4f;--dn:#c4302b;--acc:#2f6fed}
[data-theme=dark]{--bg:#0f1218;--card:#171b23;--fg:#e6e8ee;--mut:#98a2b3;--line:#2a303c;--up:#3ccf8e;--dn:#ff6b63;--acc:#6f9bff}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 Segoe UI,system-ui,sans-serif;background:var(--bg);color:var(--fg)}
.wrap{max-width:1500px;margin:0 auto;padding:20px}
h1{font-size:22px;margin:0 0 4px}.sub{color:var(--mut);margin-bottom:16px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.card b{display:block;font-size:18px}.card span{color:var(--mut);font-size:12px}
.rules{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:14px;color:var(--mut);font-size:13px}
.rules strong{color:var(--fg)}
.bar{display:flex;gap:10px;align-items:center;margin-bottom:8px}
input{padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);width:260px}
button{padding:7px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer}
.tbl{overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;white-space:nowrap}
th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:right}
th{position:sticky;top:0;background:var(--card);cursor:pointer;font-size:12px;color:var(--mut)}
td.l,th.l{text-align:left}.up{color:var(--up)}.dn{color:var(--dn)}
a{color:var(--acc);text-decoration:none;font-weight:600}
.pill{padding:2px 8px;border-radius:20px;font-size:12px;font-weight:600}
.LONG{background:rgba(15,138,79,.12);color:var(--up)}.SHORT{background:rgba(196,48,43,.12);color:var(--dn)}
.foot{color:var(--mut);font-size:12px;margin-top:12px}
.kb{padding:3px 9px;border-radius:6px;font-weight:700;font-size:12px;cursor:pointer;border:1px solid var(--line)}
.kb.BUY{background:#0f8a4f;color:#fff;border-color:#0f8a4f}.kb.SELL{background:#c4302b;color:#fff;border-color:#c4302b}
.kb.sl{background:var(--card);color:var(--fg)}.muted{color:var(--mut);font-size:12px}
</style></head><body><div class="wrap">
<h1>Intraday Filter &middot; __MODE__</h1>
<div class="sub">Generated __GEN__ &middot; __ASOF__</div>
<div class="cards">__CARDS__</div>
<div class="rules">__RULES__</div>
<div class="bar"><input id="q" placeholder="Search symbol / tag..." oninput="f()">
<button onclick="t()">Light / Dark</button><span id="n" style="color:var(--mut)"></span></div>
<div class="tbl">__TABLE__</div>
<div class="foot">Data: Yahoo Finance (may lag a few minutes). Symbols open the chart in Kite (TradingView if Kite is unavailable). Click a column header to sort.
Levels are mechanical calculations for planning, not recommendations. Educational tool, not investment advice.</div>
</div>
<form id="kf" method="post" action="https://kite.zerodha.com/connect/basket" target="_blank" style="display:none">
<input type="hidden" name="api_key" value="__KITEKEY__"><input type="hidden" id="kd" name="data" value=""></form>
<script>
function kite(b){document.getElementById('kd').value=b.dataset.b;document.getElementById('kf').submit();}
function t(){var d=document.documentElement;var v=d.dataset.theme==='dark'?'':'dark';d.dataset.theme=v;try{localStorage.setItem('ith',v)}catch(e){}}
try{document.documentElement.dataset.theme=localStorage.getItem('ith')||''}catch(e){}
function f(){var q=document.getElementById('q').value.toLowerCase(),n=0;document.querySelectorAll('tbody tr').forEach(function(r){var s=r.innerText.toLowerCase().indexOf(q)>-1;r.style.display=s?'':'none';if(s)n++});document.getElementById('n').innerText=n+' rows'}
document.querySelectorAll('th').forEach(function(h,i){h.onclick=function(){var tb=h.closest('table').tBodies[0],rs=[].slice.call(tb.rows),a=h.dataset.a!=='1';h.dataset.a=a?'1':'0';
rs.sort(function(x,y){var p=x.cells[i].dataset.v||x.cells[i].innerText,q=y.cells[i].dataset.v||y.cells[i].innerText,P=parseFloat(p),Q=parseFloat(q);
if(!isNaN(P)&&!isNaN(Q))return a?P-Q:Q-P;return a?p.localeCompare(q):q.localeCompare(p)});rs.forEach(function(r){tb.appendChild(r)})}});f();
</script></body></html>"""


def fmt_cell(col: str, v) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return '<td data-v="-9e9">-</td>'
    if col == "Symbol":
        return f'<td class="l"><a href="{chart_url(v)}" target="_blank">{v}</a></td>'
    if col == "Bias":
        return f'<td class="l"><span class="pill {v}">{v}</span></td>'
    if col == "Action":
        cls = "up" if v.startswith("BUY") else "dn" if v.startswith("SELL") else ""
        return f'<td class="l {cls}" style="font-weight:600">{v}</td>'
    if col in ("Tags", "Note", "Trend", "OR status", "Setup"):
        return f'<td class="l">{v}</td>'
    if col in ("Qty", "Risk Rs", "Reward Rs", "Score", "Rank", "Max qty"):
        return f'<td data-v="{v}">{int(v):,}</td>'
    if col in ("Chg%", "Gap%", "vsVWAP%"):
        cls = "up" if v > 0 else "dn" if v < 0 else ""
        return f'<td class="{cls}" data-v="{v}">{v:+.2f}</td>'
    if isinstance(v, (float, np.floating)):
        return f'<td data-v="{v}">{v:,.2f}</td>'
    return f'<td data-v="{v}">{v}</td>'


def write_outputs(mode: str, df: pd.DataFrame, ctx: dict, open_browser: bool) -> Path:
    gen = now_ist()
    show_kite = mode == "live" and "Action" in df.columns
    if df.empty:
        table = "<p style='padding:16px'>No stocks passed the filters right now.</p>"
    else:
        lefts = ("Symbol", "Action", "Bias", "Tags", "Note", "Trend", "OR status", "Setup")
        head = ""
        for c in df.columns:
            head += f'<th class="{"l" if c in lefts else ""}">{c}</th>'
            if show_kite and c == "Action":
                head += '<th class="l">Kite</th>'
        body = ""
        for _, r in df.iterrows():
            cells = ""
            for c in df.columns:
                cells += fmt_cell(c, r[c])
                if show_kite and c == "Action":
                    cells += kite_cell(r)
            body += f"<tr>{cells}</tr>"
        table = f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    cards = [
        ("Capital / position", f"Rs {CFG['capital']:,}"),
        ("Risk per trade", f"Rs {CFG['risk_per_trade']}"),
        ("Daily max loss", f"Rs {CFG['daily_max_loss']}"),
        ("Max trades / day", CFG["max_trades_per_day"]),
    ]
    if mode == "live":
        cards += [("Nifty", f"{ctx.get('market','?')} ({ctx.get('nifty_chg', 0):+.2f}%)"),
                  ("In play / scanned", f"{ctx.get('in_play', 0)} / {ctx.get('scanned', 0)}")]
        asof = ctx.get("as_of", "")
        kite_note = ("<br><strong>Kite buttons:</strong> <em>BUY/SELL</em> opens Kite with the entry filled in as a stop-limit "
                     "order (triggers at Entry, never fills more than 0.5% past it, intraday MIS, exact Qty) - check it and "
                     "place it yourself. On WAIT-for-pullback rows it is a LIMIT order at Entry instead, which fills only if price comes back to that level (never higher). A stop order fills as soon as price touches Entry; to follow the tested rule, click it "
                     "after the 5-min candle closes beyond Entry. <em>SL</em>: click ONLY after the entry has filled - it places "
                     "the stop-loss. Target: watch for it or place a LIMIT exit yourself, and cancel the other exit order as "
                     "soon as one fills (otherwise it can open a new position)."
                     if KITE["api_key"] else
                     "<br><strong>Kite:</strong> symbols open Kite charts. For pre-filled order buttons add your Kite api_key "
                     "in kite_config.ini.")
        rules = ("<strong>Follow the Action column.</strong> <em>BUY above X</em>: buy only when a 5-min candle "
                 "closes above X while price is above VWAP. <em>SELL below X</em>: sell first when a 5-min candle "
                 "closes below X while price is below VWAP. <em>WAIT for pullback to VWAP</em>: the breakout already "
                 "happened - don't chase; enter only if price comes back to VWAP and then crosses X. "
                 "<em>SKIP</em>: don't trade it today. "
                 "&middot; Place the stop-loss at <em>Stop</em> immediately &middot; book at <em>Target</em> (2R) "
                 "&middot; buy/sell exactly <em>Qty</em> shares &middot; no new entries after 2:00 PM &middot; exit "
                 "everything by 3:10 PM &middot; stop for the day after 2 losses in a row or Rs "
                 f"{CFG['daily_max_loss']} loss." + kite_note)
    else:
        asof = (f"Daily data up to {ctx.get('data_date', '-')} &middot; NSE bhavcopy: {ctx.get('bhav', '-')}")
        rules = ("<strong>Tomorrow's plan:</strong> add the top 5-8 to your TradingView/Kite watchlist &middot; set "
                 "alerts at <em>Long above</em> (today's high) and <em>Short below</em> (today's low) &middot; "
                 "at 9:30 AM run the LIVE scan and trade only names that also show up there. "
                 "<strong>Delivery:</strong> <em>High delivery</em> = Deliv% &ge; 1.5&times; its 20-day average on a "
                 "high-volume day (real buyers/sellers, move more likely to follow through); <em>Low delivery</em> = "
                 "mostly intraday churn, moves fade more often. Skip stocks that closed at a circuit limit.")
    card_html = "".join(f"<div class='card'><span>{k}</span><b>{v}</b></div>" for k, v in cards)
    html = (HTML.replace("__MODE__", mode.upper()).replace("__GEN__", gen.strftime("%d-%m-%Y %H:%M IST"))
            .replace("__ASOF__", asof).replace("__CARDS__", card_html).replace("__RULES__", rules)
            .replace("__TABLE__", table).replace("__KITEKEY__", htmlmod.escape(KITE["api_key"], quote=True)))
    main = HERE / "Intraday Filter.html"
    main.write_text(html, encoding="utf-8")
    rep = HERE / "reports" / "intraday"
    rep.mkdir(parents=True, exist_ok=True)
    dated = rep / f"intraday_{mode}_{gen:%d-%m-%Y_%H%M}.html"
    dated.write_text(html, encoding="utf-8")
    df.to_csv(HERE / "intraday_filter.csv", index=False)
    log(f"Saved {main.name} ({len(df)} rows) and intraday_filter.csv")
    if open_browser:
        webbrowser.open(main.as_uri())
    return dated


# --------------------------------------------------------------------------
def pick_mode() -> str:
    n = now_ist()
    if n.weekday() >= 5:
        return "watchlist"
    t = n.time()
    return "live" if dtime(9, 20) <= t <= dtime(15, 30) else "watchlist"


# --------------------------------------------------------------------------
# EMAIL (Gmail SMTP + App Password from email_config.ini)
# --------------------------------------------------------------------------
INI_TEMPLATE = """; Email settings for intraday_filter.py  (keep this file private)
; sender        = the Gmail address that sends the report
; app_password  = a 16-letter Google App Password for that account
;                 (Google Account > Security > 2-Step Verification > App passwords)
;                 NOT your normal Gmail password
; to / bcc      = comma-separated addresses
[email]
sender =
app_password =
to =
bcc =
"""


def load_email_cfg() -> dict | None:
    if not EMAIL_INI.exists():
        EMAIL_INI.write_text(INI_TEMPLATE, encoding="utf-8")
        log(f"Created {EMAIL_INI.name} - fill in sender and app_password, then run again")
        return None
    cp = configparser.ConfigParser()
    cp.read(EMAIL_INI, encoding="utf-8")
    if "email" not in cp:
        log(f"{EMAIL_INI.name} has no [email] section")
        return None
    e = cp["email"]
    cfg = {
        "sender": e.get("sender", "").strip(),
        "password": e.get("app_password", "").replace(" ", "").strip(),
        "to": [x.strip() for x in e.get("to", "").split(",") if x.strip()],
        "bcc": [x.strip() for x in e.get("bcc", "").split(",") if x.strip()],
    }
    if not cfg["sender"] or not cfg["password"] or not cfg["to"]:
        log(f"Email not set up: fill sender, app_password and to in {EMAIL_INI.name}")
        return None
    return cfg


def send_email(subject: str, html: str, text: str, attachments: list[Path] | None = None) -> bool:
    cfg = load_email_cfg()
    if cfg is None:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["sender"]
    msg["To"] = ", ".join(cfg["to"])
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    for p in attachments or []:
        if p.exists():
            sub = "html" if p.suffix == ".html" else "csv" if p.suffix == ".csv" else "octet-stream"
            maintype = "text" if sub in ("html", "csv") else "application"
            msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=sub, filename=p.name)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
            s.login(cfg["sender"], cfg["password"])
            s.send_message(msg, to_addrs=cfg["to"] + cfg["bcc"])
        log(f"Email sent to {', '.join(cfg['to'])}" + (f" (+{len(cfg['bcc'])} bcc)" if cfg["bcc"] else ""))
        return True
    except smtplib.SMTPAuthenticationError:
        log("Email FAILED: Gmail rejected the login - check sender and app_password (App Password, not normal password)")
    except Exception as e:  # noqa: BLE001
        log(f"Email FAILED: {e}")
    return False


def next_trading_day(d: pd.Timestamp) -> pd.Timestamp:
    n = d + pd.Timedelta(days=1)
    while n.weekday() >= 5:
        n += pd.Timedelta(days=1)
    return n


def email_report(mode: str, df: pd.DataFrame, ctx: dict, report: Path) -> bool:
    """Email-safe summary table (inline styles) + dashboard and CSV attached."""
    gen = now_ist()
    if mode == "watchlist":
        dd = pd.to_datetime(ctx.get("data_date", f"{gen:%d-%m-%Y}"), format="%d-%m-%Y")
        subject = f"Intraday Watchlist for {next_trading_day(dd):%d-%m-%Y} (data {dd:%d-%m-%Y})"
        cols = ["Rank", "Symbol", "Close", "Chg%", "RVOL(1D)", "Deliv%", "Long above", "Short below", "Max qty", "Tags"]
        intro = (f"Evening watchlist for the next trading day. Prices up to {ctx.get('data_date', '-')}; "
                 f"NSE bhavcopy: {ctx.get('bhav', '-')}.")
        plan = ("Set alerts at Long above / Short below. Watch only 9:15-9:30. Trade only names that also appear "
                "in the 9:30 live scan email. Skip stocks that closed at a circuit limit or have results/news.")
    else:
        subject = f"Intraday LIVE scan {gen:%d-%m-%Y %H:%M} - Nifty {ctx.get('market', '?')}"
        cols = ["Rank", "Symbol", "Action", "LTP", "Chg%", "RVOL", "Entry", "Stop", "Target", "Qty"]
        intro = (f"Live scan, {ctx.get('as_of', '')}. Nifty {ctx.get('market', '?')} "
                 f"({ctx.get('nifty_chg', 0):+.2f}%). In play: {ctx.get('in_play', 0)} of {ctx.get('scanned', 0)} scanned.")
        plan = ("LONG only on a 5-min close above Entry with price above VWAP (SHORT mirror). Place the stop at once. "
                "Book at Target (2R) or trail. No new entries after 2:00 PM; exit all by 3:10 PM. "
                "Stop for the day after 2 losses or Rs 200; hard limit Rs 500.")
    risk = (f"Capital Rs {CFG['capital']:,} per position (no leverage) | max risk Rs {CFG['risk_per_trade']} per trade | "
            f"max {CFG['max_trades_per_day']} trades/day")
    top = df.head(CFG["email_rows"])
    cols = [c for c in cols if c in top.columns]
    th = "".join(f'<th style="text-align:{"left" if c in ("Symbol","Action","Bias","Tags","Note","OR status","Setup") else "right"};'
                 f'padding:6px 8px;background:#f1f3f6;font-size:12px;color:#475467">{c}</th>' for c in cols)
    trs = []
    for _, r in top.iterrows():
        tds = []
        for c in cols:
            v = r[c]
            left = c in ("Symbol", "Action", "Bias", "Tags", "Note", "OR status", "Setup")
            style = f"padding:6px 8px;border-bottom:1px solid #e4e7ec;text-align:{'left' if left else 'right'}"
            if v is None or (isinstance(v, float) and math.isnan(v)):
                s = "-"
            elif c in ("Chg%",):
                style += ";color:" + ("#0f8a4f" if v > 0 else "#c4302b" if v < 0 else "#1d2330")
                s = f"{v:+.2f}"
            elif c == "Symbol":
                s = f'<a href="{chart_url(v)}" style="color:#2f6fed;font-weight:600;text-decoration:none">{v}</a>'
            elif c == "Action":
                style += ";font-weight:600;color:" + ("#0f8a4f" if str(v).startswith("BUY") else
                                                      "#c4302b" if str(v).startswith("SELL") else "#475467")
                s = str(v)
            elif c == "Bias":
                style += ";font-weight:600;color:" + ("#0f8a4f" if v == "LONG" else "#c4302b")
                s = str(v)
            elif c in ("Rank", "Qty", "Max qty"):
                s = f"{int(v)}"
            elif isinstance(v, (float, np.floating)):
                s = f"{v:,.2f}"
            else:
                s = str(v)
            tds.append(f'<td style="{style}">{s}</td>')
        trs.append("<tr>" + "".join(tds) + "</tr>")
    table = (f'<table cellspacing="0" style="border-collapse:collapse;font-size:13px">'
             f"<tr>{th}</tr>{''.join(trs)}</table>") if trs else "<p><b>No stocks passed the filters.</b></p>"
    more = f"<p>Showing top {len(top)} of {len(df)}. Full sortable dashboard and CSV attached.</p>" if len(df) else ""
    html = (f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1d2330">'
            f"<p>{intro}</p>{table}{more}<p><b>Plan:</b> {plan}</p><p style='color:#475467'>{risk}</p>"
            f"<p style='color:#98a2b3;font-size:12px'>Automated screener output - educational, not investment advice. "
            f"Open the attached HTML in a browser for the full table.</p></div>")
    text = f"{intro}\n\n" + (top[cols].to_string(index=False) if len(top) else "No stocks passed the filters.") + \
           f"\n\nPlan: {plan}\n{risk}\n\nEducational screener output, not investment advice."
    return send_email(subject, html, text, [report, HERE / "intraday_filter.csv"])


def send_failure_alert(mode: str, err: str) -> None:
    gen = now_ist()
    subject = f"Intraday {mode} scan FAILED {gen:%d-%m-%Y %H:%M}"
    body = (f"The {mode} scan failed at {gen:%d-%m-%Y %H:%M} IST, so no picks were sent "
            f"(old results are never re-sent).\n\nRun 'Run Intraday Filter.bat' on the PC to check.\n\n"
            f"Error (last lines):\n{err[-1500:]}")
    send_email(subject, "<pre style='font-family:Consolas,monospace;font-size:12px'>" +
               body.replace("&", "&amp;").replace("<", "&lt;") + "</pre>", body)


def main() -> None:
    ap = argparse.ArgumentParser(description="NSE intraday stock filter")
    ap.add_argument("--mode", choices=["auto", "watchlist", "live"], default="auto")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    ap.add_argument("--email", action="store_true", help="email the result (needs email_config.ini)")
    ap.add_argument("--scheduled", action="store_true",
                    help="Task Scheduler run: log to file, skip holidays/stale data, alert on failure")
    ap.add_argument("--test-email", action="store_true", help="send a test email and exit")
    args = ap.parse_args()

    if args.scheduled:  # pythonw has no console: write everything to a log file
        LOG_DIR.mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(LOG_DIR / "intraday.log", "a", encoding="utf-8", buffering=1)
        print("\n" + "=" * 70)

    if args.test_email:
        ok = send_email("Intraday filter - test email",
                        "<p>Email setup works. You will get the evening watchlist (~7:00 PM) "
                        "and the 9:33 AM live scan on trading days.</p>",
                        "Email setup works.")
        print("Test email sent." if ok else "Test email NOT sent - see message above.")
        return

    mode = pick_mode() if args.mode == "auto" else args.mode
    log(f"Mode: {mode.upper()}{' (scheduled)' if args.scheduled else ''}")
    today = now_ist().tz_localize(None).normalize()

    if args.scheduled and mode == "live":
        if today.weekday() >= 5:
            log("Weekend - live scan skipped")
            return
        if now_ist().time() > CFG["live_latest_run"]:
            log(f"Started after {CFG['live_latest_run']:%H:%M} (PC was off?) - live scan skipped")
            return

    load_kite()
    try:
        tickers = [s + ".NS" for s in load_universe()]
        df, ctx = run_live(tickers) if mode == "live" else run_watchlist(tickers)
    except Exception:  # noqa: BLE001
        err = traceback.format_exc()
        log("Scan FAILED:\n" + err)
        if args.email or args.scheduled:
            send_failure_alert(mode, err)
        if not args.scheduled:
            raise
        return

    # never email stale data: scheduled runs only send if the data is from today
    if args.scheduled:
        if mode == "watchlist":
            dd = ctx.get("data_date")
            if dd != f"{today:%d-%m-%Y}":
                log(f"Latest data is {dd}, not today - market holiday? No email sent.")
                args.email = False
        else:
            if ctx.get("data_day") is None or ctx["data_day"] != today:
                log("No 5-minute data for today - market holiday? No email sent.")
                return

    report = write_outputs(mode, df, ctx, not (args.no_open or args.scheduled))
    if not df.empty:
        print(df.head(10).to_string(index=False))
    if args.email:
        email_report(mode, df, ctx, report)


if __name__ == "__main__":
    main()

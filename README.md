# Intraday Screener (NSE) – phone app

A home-screen app for Android (and iPhone) showing the NSE intraday screener:
opening-range breakout + VWAP pullback levels sized for ₹5,000 capital and ₹125 risk per trade.

- **Automatic scans** on GitHub's servers: every ~10 min from 9:35 to 11:35 AM IST, plus 7:00 PM (next-day watchlist), Mon–Fri.
- **Scan now** button in the app runs a fresh scan (results in ~2–4 min).
- **Kite** chart links and pre-filled Kite order buttons (needs your Kite api_key in the app's settings).

App: https://savintambe.github.io/intraday-screener/

## Files
| File | What it is |
| --- | --- |
| `intraday_filter.py` | The screener (same as on the laptop) |
| `cloud_scan.py` | Runs a scan and writes `site/data/latest.json` |
| `.github/workflows/scan.yml` | Schedule + "Scan now" + publishing the app |
| `site/` | The phone app (index.html, manifest, service worker, icons) |
| `nifty500_list.csv` | Backup copy of the Nifty 500 list |

## One-time setup
1. Settings → Actions → General → Workflow permissions → **Read and write** → Save.
2. Settings → Pages → Source → **GitHub Actions**.
3. Actions tab → **scan** → **Run workflow** (first run publishes the app).
4. Create a fine-grained token (github.com/settings/personal-access-tokens/new): only this repository, **Actions: Read and write**. Paste it only into the app's ⚙ Settings on your phone.
5. On Android: open the app link in Chrome → ⋮ → **Install app**. On iPhone: Safari → Share → **Add to Home Screen**.

Data comes from Yahoo Finance (a few minutes behind the market). Times in the workflow are UTC (IST = UTC+5:30); GitHub may start scheduled runs a few minutes late.

Educational tool, not investment advice.

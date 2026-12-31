# 🔄 System State & Database Recovery Guide

The Quantamental Dashboard utilizes a **Dual-Storage Architecture** to maximize performance and minimize API calls. Understanding the separation between the Relational Database and the Local File Storage is critical for system maintenance and disaster recovery.

## 🏗️ The Dual-Storage Architecture

Stock Detail's **Refresh** button offers **Refresh Values** and **Repair Data**. Refresh Values runs the shared per-ticker refresh (profile, prices, fundamentals, signals, ML Confidence, Tail Risk, sentiment, live quote, news, analyst estimates, forensic scores, Reverse DCF), reports each step as done, skipped or failed, and stops starting steps after 75 seconds. The Repair Data dialog provides a controlled correction for one bad daily OHLCV bar. **Check** compares the stored Parquet bar with a fresh Yahoo fetch and adjacent days. **Repair** accepts a checked Yahoo bar or manually entered OHLCV, rejecting replacement prices over ten times adjacent closes. Manual entry is for the verified historical row for the selected date, not today's quote; tabular history is available from [FT Markets](https://markets.ft.com/data). If no verified replacement is available, **Remove invalid bar** deletes the selected bar from Parquet and its `quant_signals`/`score_history` records, provided at least one other bar remains. This leaves a gap in the chart, and the removed date is kept out of later Yahoo downloads. Corrections are stored in `data/price_repairs.json` and reapplied after later Yahoo downloads, so a recurring source error cannot immediately undo a repair. The file fingerprint prevents applying a stale Check after another data refresh. After a repair or removal, the technical indicator columns stored in `quant_signals` are recomputed from the affected date forward, and, when the ticker is held or on the Watchlist, the Portfolio X-ray risk cache, Portfolio Heat Index and account performance figures are refreshed in the background. Point-in-time records are deliberately left as recorded: `score_history`, the stored `composite_score`/`overall_signal`, account value snapshots, trained ML models and alerts already sent. The latest row's daily-scan-only columns (52-week position, volume profile, Keltner) are rewritten by the next Daily Quant Screener run.

### 1. The Relational Database (`data/analysis.db`)
This SQLite database stores all structured, queryable data:
* **Scores & Quant Score Bands:** The composite scores (−100 to +100) and their bands (for example "HIGH TECHNICAL SCORE").
* **Algorithmic Breakdown:** The text-based explanations of why an asset received its score.
* **Setup Tags:** The UI badges (e.g., `🔥 VCP Breakout`, `🐂 Bullish Engulfing`).
* **Fundamental Data:** P/E ratios, Debt-to-Equity, Sector classifications.
* **Risk Metrics:** Value at Risk (VaR), CVaR, and Machine Learning Confidence Scores.

### 2. Local File Storage (`data/historical/*.parquet`)
These highly compressed files store raw time-series data:
* **Daily OHLCV Data:** 2 years of daily Open, High, Low, Close, and Volume data.
* **Intraday Data:** 5-minute interval data for the current trading session.
* **Account Value Prices:** `data/ledger_prices/` holds the full daily closes used for the past values of accounts.
* **Chart Rendering:** The interactive Plotly charts are drawn *directly* from these Parquet files, bypassing the SQLite database entirely.

---

## ⚠️ What Happens During a Database Reset?

To delete it by hand, stop the service first and delete `analysis.db`, `analysis.db-wal` and `analysis.db-shm` together: the last two can stay on disk after shutdown.

If you delete or reset `analysis.db` (e.g., using `clean_db.py` or manually deleting the file), you will observe the following UI behaviors:

1. **Charts Still Work:** Because the `.parquet` files survive the DB wipe, your interactive charts will continue to render seamlessly.
2. **Missing Tags & Verdicts:** The UI will default to a "UNIVERSE SCAN ONLY" placeholder state. You will lose the "Quant Score Band" box, the "Algorithmic Breakdown", and all colorful setup tags.
3. **Missing Chart Annotations (▲ / ▼):** While the charts render, the specific up/down triangle markers for candlestick patterns may disappear. These markers are calculated on-the-fly using the last 14 days of data, but rely on the `QuantEngine` having processed the data properly to confirm the setups.

---

## 🛠️ The System Rebuild Protocol

To restore the dashboard to its full institutional capacity after a database wipe, you must trigger the core background engines to recalculate the mathematical models and repopulate `analysis.db`.

Navigate to the **⚙️ Settings** page in the Web UI and execute the following steps strictly in order:

### Step 1: Rebuild the Quantitative Models
* **Action:** Open the *Background Automation Schedulers* card and, in the *Quantamental Analysis Engine* panel, click **"↻ Force Update Analysis Models"**.
* **What it does:** 1. Triggers `DataEngine.update_all_data()` to ensure your `.parquet` files are perfectly synced.
  2. Executes `QuantEngine.run_all()` to recalculate every moving average, RSI, setup, score, and candlestick pattern.
  3. Repopulates the `stock_signals` table in the database.

### Step 2: Rebuild the AI & Risk Metrics
Start each action after the background notifications report that the one before it has finished.

1. In the *Machine Learning & AI Engine* card, click **"▶️ Run Backfill Now"**. It rebuilds the 2-year historical feature vectors required for machine learning.
2. In the same card, click **"▶️ Run Training Now"**. It retrains the XGBoost/RandomForest ensemble with its per-exchange Beta calibration (`models/ml_ensemble.joblib`).
3. In the *Background Automation Schedulers* card, in the *Daily Quant Screener (Portfolio & Watchlist)* panel, click **"▶️ Run Daily Scan Now"**. It recalculates the technical signals, ML Confidence and VaR (Value at Risk) for your tracked assets; when the scan of the current UTC day is already complete, the technical signals are calculated only for the tickers without a recent signal row.

Once the background notifications confirm these tasks are complete, refresh your dashboard. The VaR figures are calculated last and can arrive after the final notification. The Quant Score Band, Algorithmic Breakdown, and all mathematical tags will be fully restored.
---

## Password Reset Procedures

The dashboard uses PBKDF2-SHA256 password hashing. The hash is stored as `DASHBOARD_PASSWORD_HASH` in `.env`; the plaintext `DASHBOARD_PASSWORD` key is cleared after the first password change.

There are three ways to reset the admin password if you are locked out. The first two need a shell on the server; the self-service reset needs a configured email or Nextcloud Talk channel. There is no unauthenticated browser reset page and no config flag that opens one, because either would let anyone who can reach the app set the password.

---

### Option 1 — Console Script (recommended)

Run the following from the project root on the server:

```bash
source venv/bin/activate
python -m ops.reset_admin_password
```

The script prompts for a new password, hashes it, and writes it to `.env`. It also raises `SESSION_EPOCH` (so every existing browser session is signed out) and clears any failed-login lockout. The password must be at least 12 characters and not on the common-password list. **Restart the app afterwards for the change to take effect.**

---

### Option 2 — Direct `.env` edit

If the console script is not feasible you can edit `.env` directly:

1. Run this Python one-liner on the server to generate a hash:

   ```bash
   python3 -c "
   import hashlib, os
   pw = input('New password: ')
   salt = os.urandom(32)
   dk = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, 600000)
   print('pbkdf2:sha256:600000:' + salt.hex() + ':' + dk.hex())
   "
   ```

2. Paste the output as the value of `DASHBOARD_PASSWORD_HASH` in `.env`, and set `DASHBOARD_PASSWORD=`. To sign out existing browser sessions as well, raise `SESSION_EPOCH` by one (add `SESSION_EPOCH=1` if the key is absent).

3. Restart the app.

---

### Self-Service Reset (for users who know their email)

Users can initiate a reset from the login page by clicking **Forgot password?**.

Prerequisites — configure in **Settings → User Account**:
- `ACCOUNT_EMAIL` — the registered email address
- For email delivery: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` in `.env`
- Without SMTP (or if SMTP fails): the reset link is sent via **Nextcloud Talk** if configured. If neither works nothing is issued or logged; use the console script.

Reset links expire after **1 hour** and are single-use; requesting a new link invalidates every older one. The request always returns the same reply immediately, whether or not the email matches. Both reset routes are rate-limited (3 requests per hour to request a link, 10 per hour to redeem one).

### Failed-login lockout

Five consecutive wrong passwords (sign-in, step-up or change-password) lock the account: every attempt, even with the correct password, is refused for 30 seconds, then 60, 120 and so on up to 15 minutes. The lockout is stored in the `login_throttle` table and survives a restart. It clears on its own, on a correct password after it expires, on any password change or reset, and when `python -m ops.reset_admin_password` is run. API-key access (Home Assistant, scripts) is never locked out. The **Failed Login Alert** notification (Settings → Notification Settings) fires when the lockout begins.

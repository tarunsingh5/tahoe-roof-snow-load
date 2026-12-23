# Tahoe Roof Snow Load Dashboard & Daily Automation

Live dashboard for a **Meyers / South Lake Tahoe Home (~6,300 ft, El Dorado County, CA)** built with GitHub Pages and GitHub Actions.

- **Live Dashboard:** https://tarunsingh5.github.io/tahoe-roof-snow-load/
- **Repository:** https://github.com/tarunsingh5/tahoe-roof-snow-load

> **Disclaimer:** This is a meteorological estimate, not a structural inspection. Actual loads vary with wind drifting, valleys, attic heat loss, shading, and ice dams. Verify exact engineered ratings against the 2004 El Dorado County permitted truss plans.

## Architecture

| File | Purpose |
| --- | --- |
| `index.html` | Static interactive dashboard (Chart.js, scenario toggle, footprint slider). Fetches `./data.json` with an embedded Dec 23, 2026 baseline fallback. |
| `data.json` | Regenerated hourly during snow season (Nov 1 – Apr 30) by GitHub Actions with live NOHRSC SWE observations, NWS Reno alerts, KTVL climate summary, Open-Meteo 10-day forecast, and computed psf/lb summaries. |
| `state.json` | Non-sensitive pipeline state (`last_reset_at`, `reset_load_psf`, `last_email_sent_date`, `latest_photo_observation`, last processed email IDs/UIDs). |
| `scripts/update_snow_load.py` | Main ETL, physics engine, seasonal gate, hourly/daily email gate, reply/photo parser, and email sender (supports both Gmail API OAuth2 and Gmail App Password SMTP/IMAP). |
| `scripts/get_gmail_refresh_token.py` | Local helper to generate a Gmail API OAuth2 refresh token for GitHub Secrets (Option B). |
| `.github/workflows/update-snow-load.yml` | Runs hourly during Nov 1 – Apr 30 to refresh the dashboard and check Gmail replies, sends the daily email once at ~8:00 AM `America/Los_Angeles` (with next-hour fallback if delayed), and checks off-season (May 1 – Oct 31) once daily at 8:00 AM Pacific. |

## Physics & Thresholds

- **SWE conversion:** `1 in` liquid water = `5.2 psf`
- **SLR:** `9:1` (warm/wet Sierra snow or rain mix) to `12:1` (cold dry powder)
- **Open-Meteo adjustment:** Derives physical snow SWE as `max(0, precipitation_sum - rain_sum)` rather than dividing Open-Meteo's fixed 7:1 `snowfall_sum` by SLR.
- **Scenarios:**
  - **Pitched Roof (photo-refined comp shingle, ~4:12–5:12, zero sliding):** `0.90` snow / `0.75` rain-on-snow retention
  - **Ground / Flat Baseline:** `1.00` snow / `0.80` rain-on-snow retention
- **Action Thresholds (calibrated to 2023 deflection history; est. `P_f = 105 psf` from legacy `P_g = 150 psf`):**
  - **Safe:** `< 40 psf`
  - **Monitor:** `40 to < 55 psf`
  - **Clear Roof:** `>= 55 psf`

## Privacy Boundary (Public Repo)

| Safe in Public Repo | Kept Private in GitHub Secrets |
| --- | --- |
| Weather observations & forecasts | Recipient / sender email addresses (`REPORT_TO_EMAIL`, `GMAIL_USER`) |
| Calculated psf / lb loads & UI | Gmail App Password or OAuth2 tokens (`GMAIL_APP_PASSWORD`, `GMAIL_*`) |
| Generic area label (`Meyers / South Lake Tahoe Home`) | Exact street address, cross street, APN, vendor quotes |
| Non-sensitive structured photo summary | Optional `GEMINI_API_KEY` and raw roof photos (never committed) |

## Configure GitHub Secrets

Go to **Settings → Secrets and variables → Actions → New repository secret**.

### Required for Both Email Options
- `REPORT_TO_EMAIL` — Destination email address for daily reports (also used to verify authorized replies for snow-removal resets and roof photos).
- `DASHBOARD_URL` — `https://tarunsingh5.github.io/tahoe-roof-snow-load/`

### Choose One Email Backend (Auto-Detected; OAuth2 Preferred if Both Set)

#### Option A: Gmail App Password (Simplest — 2 Secrets)
1. Enable 2-Step Verification on your Google Account.
2. Create an App Password at https://myaccount.google.com/apppasswords.
3. Add these secrets:
   - `GMAIL_USER` — Your Gmail address
   - `GMAIL_APP_PASSWORD` — The 16-character App Password

#### Option B: Gmail API OAuth2 (3 Secrets)
1. In Google Cloud Console, enable the **Gmail API** and create an OAuth 2.0 **Desktop App** credential (`client_secret.json`).
2. Run locally:
   ```bash
   python scripts/get_gmail_refresh_token.py --client-secrets client_secret.json
   ```
3. Add the printed secrets:
   - `GMAIL_CLIENT_ID`
   - `GMAIL_CLIENT_SECRET`
   - `GMAIL_REFRESH_TOKEN`

### Optional: Automatic Roof Photo Analysis
- `GEMINI_API_KEY` — Enables structured depth/drifting/icicle extraction via Gemini 2.5 Flash when you reply to a daily report email with a roof photo attachment. Raw photos are never saved or committed to the repo.

## Local Testing & Manual Reset

```bash
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
python3 scripts/update_snow_load.py --dry-run
```

You can also trigger a run or manual snow-removal reset from the GitHub **Actions → Update Tahoe Roof Snow Load → Run workflow** button (`skip_email`, `force_season`, `reset_at`, `reset_load_psf`).

## Verification & Cutover Checklist

Keep the existing Gemini daily schedule (**"Update Tahoe roof snow load"**) active and untouched until all checks pass:

1. **Repo & Pages Deploy:** Confirm https://tarunsingh5.github.io/tahoe-roof-snow-load/ renders the Dec 23 baseline (`5.6 psf` pitched / `6.2 psf` flat current; `47.8 psf` / `52.8 psf` peak Jan 2), both scenarios, chart tooltips, and footprint slider.
2. **GitHub Secrets Audit:** Confirm all email/API secrets are stored only in GitHub Actions Secrets and never committed or logged.
3. **Manual Workflow Test:** Run `workflow_dispatch` manually; confirm `data.json` commits cleanly, Pages updates, and the test email arrives with the dashboard link and reply footer.
4. **Reply & Reset Test:** Reply to the test email with a sample snow-removal note (or test via `workflow_dispatch` `reset_at` input), re-run, and verify the baseline resets without leaking email/photo content into git.
5. **Side-by-Side Comparison (2–3 Days):** Compare daily ~8:00 AM Pacific emails against the existing Gemini schedule (current psf, peak 10-day psf, ROS flags, NWS watches, icicle watch).
6. **Final Cutover:** Once satisfied, pause (do not delete immediately) the existing Gemini schedule as a backup.

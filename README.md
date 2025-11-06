## Fittest of the Coast 2025 — Team PRO/RX Co-Ed Scraper

This repository contains a Python scraper that extracts the full leaderboard and individual results for the Team PRO/RX Co-Ed division of "Fittest of the Coast – Online Qualifier 2025" from `https://competitioncorner.net/ff/17882/results#team_116436`.

### Features
- JSON-first approach using `requests` with polite headers and 1 rps + jitter
- Automatic endpoint discovery via Playwright network capture
- Deterministic Playwright DOM scraping fallback (no captchas expected)
- Saves raw JSON and captures to `/raw/` for reproducibility
- Produces two CSVs:
  - `leaderboard_wide.csv` — one row per team with per-workout team and athlete metrics
  - `individuals_long.csv` — one row per athlete per workout

### Project Layout
- `fitcoast_scraper.py`
- `requirements.txt`
- `README.md`
- `raw/` (created automatically)

### Setup

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python -m playwright install
```

### How endpoints were discovered

Open DevTools on the division results page, switch to the "Team PRO/RX Co-Ed" tab, click a team to open its modal, expand "View Individual Results", and watch Network → XHR/Fetch. The script automates this process using Playwright to log the observed XHR URLs and persists a summary into `raw/discovered_endpoints.json` and the full capture into `raw/network_capture.json`. When possible, the script reuses these endpoints via `requests` for faster, cleaner scraping.

### Run (Phase 1 — sample few rows)

```bash
python fitcoast_scraper.py --limit 5 --headless
```

This will:
- Attempt JSON endpoints first (via discovery),
- Fall back to Playwright DOM scraping if needed,
- Save `leaderboard_wide.csv` and `individuals_long.csv`,
- Print compact previews of the first few rows,
- STOP and await your confirmation.

### Run (Full)

After confirmation in chat:

```bash
python fitcoast_scraper.py --headless
```

This will produce complete CSVs for the entire division.

### Notes
- User-Agent: `fitcoast-scraper/1.0 (+contact@example.com)`
- Rate limiting: ~1 rps plus jitter; configurable via `--sleep` (ms)
- Time parsing: `M:SS` or `MM:SS` → seconds; other formats yield `None`
- Idempotent: re-running overwrites CSVs



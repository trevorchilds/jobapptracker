# Job Application Tracker (Gmail + Google Calendar)

This project includes:
- `job_tracker.py`: builds tracker data from Gmail + Calendar
- `app.py`: private web app for viewing + syncing data

Generated outputs:
- `job_tracker.csv`
- `job_tracker.md`

## 1) Create Google API credentials

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create/select a project.
3. Enable APIs:
   - Gmail API
   - Google Calendar API
4. Configure OAuth consent screen:
   - External app
   - Add scopes:
     - `https://www.googleapis.com/auth/gmail.readonly`
     - `https://www.googleapis.com/auth/calendar.readonly`
   - Add your Google account as a test user
5. Create OAuth client:
   - Credentials -> Create credentials -> OAuth client ID
   - Application type: Desktop app
6. Download JSON and place it at `credentials.json` in this folder.

## 2) Install dependencies

```bash
cd "/Users/adamzabarsky/Documents/CHIEF OF STAFF"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 3) Build tracker data

```bash
python3 job_tracker.py
```

First run opens browser OAuth and writes `token.json`.

## 4) Run private live web app

Set a password first:

```bash
export TRACKER_PASSWORD="use-a-strong-password"
export TRACKER_SECRET_KEY="another-random-long-string"
python3 app.py
```

Then open: [http://127.0.0.1:5050](http://127.0.0.1:5050)

What you get:
- password-protected access
- filters for status/heard back/search
- sorting by company/applied/status
- summary counts
- direct links to job descriptions
- direct links to original Gmail threads (when available)
- per-row `Trash` action to hide inaccurate rows across future syncs
- per-row inline `Edit` for company/role with persistent overrides across syncs
- add confirmed applications manually by pasting a Gmail thread link
- **Sync Gmail + Calendar** button to refresh `job_tracker.csv` live

## Optional env vars

- `TRACKER_HOST` (default `127.0.0.1`)
- `TRACKER_PORT` (default `5050`)
- `TRACKER_CSV_PATH` (default `job_tracker.csv`)
- `TRACKER_DEBUG=1` for debug mode

## Notes

- Keep `credentials.json` and `token.json` private.
- For strict local privacy, keep host as `127.0.0.1`.

## Regression tests

Focused tests for link parsing/manual-add/date and URL-matching regressions are in:
- `tests/test_regressions.py`

Run locally:

```bash
cd "/Users/adamzabarsky/Documents/CHIEF OF STAFF"
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

Or via Make:

```bash
make test
```

## Pre-commit hook

This repo includes a pre-commit hook that runs `pytest -q`.

Install it from the repository root:

```bash
make hook-install
```

If you are not in a git repository yet, initialize git first or run the installer from your actual repo root.

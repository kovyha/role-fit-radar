# Skills & Local Commands

## Package manager

This project uses `uv`. Always prefix Python/pytest/ruff commands with `uv run`.

## Linting

```bash
# Check for issues
uv run ruff check .

# Auto-fix safe issues
uv run ruff check . --fix
```

## Running tests

```bash
# All tests
uv run pytest tests/ -v

# Single source
uv run pytest tests/test_greenhouse.py -v
uv run pytest tests/test_gmail_linkedin.py -v
uv run pytest tests/test_efinancialcareers.py -v
```

Tests use `unittest.mock` to avoid real network calls — safe to run locally at any time.

## Test scripts per data source

| Source file | Test file | What it covers |
|---|---|---|
| `sources/greenhouse.py` | `tests/test_greenhouse.py` | Greenhouse API fetch, location filter, HTML stripping, content truncation |
| `sources/gmail_linkedin.py` | `tests/test_gmail_linkedin.py` | IMAP login, job-card parsing (ignores "Jobs similar to" header and "Apply now" buttons), guest-API description fetch with retry/backoff and pacing, posting-over-card field precedence, title filter (blocklist only by default; the email card's title is checked before the description fetch and the posting's own title again after it), `main.py` passing the config's allowlist and blocklist to the source |
| `sources/efinancialcareers.py` | `tests/test_efinancialcareers.py` | Playwright browser automation, keyword/location URL encoding, user-agent headers |
| `sources/ashby.py` | `tests/test_ashby.py` | Ashby ATS API fetch, title filtering, seen-URL skip, required fields |
| `sources/eightfold.py` | `tests/test_eightfold.py` | Eightfold pagination, title filtering, HTML stripping, content truncation |
| `sources/google_careers.py` | `tests/test_google_careers.py` | Google Careers embedded-data extraction, pagination, location/title filtering, seen-URL skip, HTTP error |
| `sources/workable.py` | `tests/test_workable.py` | Workable list API paging by nextPage token, multi/hidden/remote locations, title filtering, seen-URL skip with no description call, list/description failures, description + requirements + benefits content |
| `sources/successfactors.py` | `tests/test_successfactors.py` | SuccessFactors results-table parsing (facility/department variants), startrow paging to the label's total, "no results" page vs unrecognised page, title filtering, seen-URL skip, description and posting-date parsing |
| `sources/citadel.py` | `tests/test_citadel.py` | Playwright listing (carousel cards ignored, Next-button paging with retry, count check), local location/title filtering, seen-URL skip, each role page loaded in a fresh browser session, challenge that clears vs one that doesn't, Cloudflare refusal stopping further fetches with one error, listing-failure message naming the HTTP status and page title, JSON-LD parsing |
| `sources/balyasny.py` | `tests/test_balyasny.py` | Aura Apex guest calls (list + per-role description), multi-location matching, title filtering, seen-URL skip with no description call, HTTP / Aura-error / non-JSON failures, "Posted N Days Ago" → date, detail-URL building |
| `sources/file_mode.py` | `tests/test_file_mode.py` | Google Doc URL export, URL dispatch by content-type, local file loading, directory scan, error skipping |

### Adding a new source

1. Create `sources/<name>.py`.
2. Create `tests/test_<name>.py` with at minimum: happy path, empty result, and error/exception cases.
3. Add a row to the table above.
4. Add the source to `config.py` COMPANIES list and wire it into `main.py`.
5. Log every failure at `logger.warning` or `logger.error` — `main.py` surfaces WARNING+ lines as "Source Issues" in the digest email; anything lower is invisible (see `CLAUDE.md`).
6. Update `README.md` with any new env vars or configuration.

## Debugging sources locally

`debug_gmail_efc.py` tests Gmail/LinkedIn IMAP fetching and eFC scraping without writing to Sheets or sending email. Runs eFC with one keyword for speed.

```bash
# Uses first term from TITLE_TERMS by default
uv run python debug_gmail_efc.py

# Override the keyword
EFC_KEYWORD="VWAP" uv run python debug_gmail_efc.py
```

Requires `GMAIL_USER`, `GMAIL_APP_PASSWORD` in the environment. Not committed (gitignored).

## Running the full pipeline (dry-run)

```bash
# Requires real credentials in environment — do not run in CI without secrets
uv run python main.py

# Enable DEBUG logging — shows per-source title filter breakdown (fetched / blocked / kept)
uv run python main.py --debug
```

The `--debug` flag is also available as a manual-dispatch input in `.github/workflows/scan.yml` (set the `debug` input to `true` when triggering a run from the GitHub Actions UI).

## Environment variables required

| Variable | Purpose |
|---|---|
| `GMAIL_USER` | Gmail address used for sending summary emails and IMAP access |
| `GMAIL_APP_PASSWORD` | Gmail App Password (spaces optional, will be stripped) |
| `ANTHROPIC_API_KEY` | Claude API key for job fit assessments |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Service account JSON for Google Sheets access |
| `SHEET_ID` | Google Sheet ID (from the sheet URL) |

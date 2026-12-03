# role-fit-radar

Scans target company job boards daily, assesses each new role against your profile using Claude, logs results to Google Sheets, and emails a summary.

---

## Setup — one-time steps

### 1. Google Cloud

1. Go to [console.cloud.google.com](https://console.cloud.google.com)
2. Create a new project: `role-fit-radar`
3. Enable two APIs: **Google Sheets API** and **Google Drive API**
4. Create a **Service Account**:
   - IAM & Admin → Service Accounts → Create
   - No role needed at project level
   - Create a JSON key — download it
5. Copy the `client_email` from the JSON key (looks like `xxx@role-fit-radar.iam.gserviceaccount.com`)

### 2. Google Sheet

1. Create a new Google Sheet
2. Rename it `role-fit-radar`
3. Create two tabs: `Jobs` and `Profile`
4. **Share the sheet** with the service account email (Editor access)
5. Copy the Sheet ID from the URL: `https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit`

### 3. Profile tab

In the `Profile` tab, write your background as key-value rows:

| Field | Value |
|-------|-------|
| Name | blah |
| Current Level | blah |
| Years Experience | blah |
| Core Stack | blah |
| Domain | blah |
| ML Experience | blah |
| LLM/Agent Work | blahy |
| Education | blah |
| Target Roles | blah |
| Seniority | blah |
| Exclusions | blah |

Extend or edit freely — the LLM reads this tab directly. Scoring relies on three rows by name: **Target Roles** and **Seniority** set each role's start score, and **Exclusions** lists role types to skip (it replaces the old "Deal Breakers" row).

**How a role's score and label are set:** the model sorts the ad's qualifications into hard and soft, maps each hard one to profile evidence (written to the `Requirement Evidence` column), and sets a start score from the profile's Target Roles and Seniority rows, checking Exclusions first. Each unmet hard qualification gets a deduction: 3 if the job's core work depends on it, 2 if important, 1 if secondary. Python computes start − 3 per core gap − the other gaps, which together cost at most `NON_CORE_DEDUCTION_CAP`. A role is hidden (Skip) only for a profile-rule Skip, two or more core gaps, an off-track role scoring 3 or less, or any score of 2 or less; otherwise it is shown, as Apply at `APPLY_THRESHOLD` or above, else Maybe. A reasoning starting with `MS-MIRROR:` is never hidden. The digest email ("Score working") and the sheet show the arithmetic point by point.

### 4. Gmail App Password

1. Google Account → Security → 2-Step Verification → App Passwords
2. Generate one for "Mail" / "Other"
3. Save the 16-character password

### 5. GitHub Secrets

In your GitHub repo: Settings → Secrets and variables → Actions → New repository secret

| Secret name | Value |
|-------------|-------|
| `ANTHROPIC_API_KEY` | Your Anthropic API key |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Full contents of the service account JSON key file |
| `GMAIL_APP_PASSWORD` | 16-character app password from step 4 |
| `SHEET_ID` | Sheet ID from step 2 |

---

## Adding more companies

In `config.py`, add to the `COMPANIES` list:

```python
# Greenhouse:
{"name": "Anthropic", "source": "greenhouse", "board": "anthropic",
 "local_allowlist": frozenset(), "local_blocklist": TITLE_BLOCKLIST}

# Google Careers (Alphabet companies — "org" is the site's company filter, e.g. "DeepMind", "Waymo"):
{"name": "DeepMind", "source": "google_careers", "org": "DeepMind",
 "local_allowlist": frozenset(), "local_blocklist": TITLE_BLOCKLIST}

# Ashby:
{"name": "Acme Corp", "source": "ashby", "org": "acmecorp",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Eightfold:
{"name": "Millennium", "source": "eightfold", "domain": "mlp.com",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Balyasny (its own Salesforce careers site — no board/tenant params):
{"name": "Balyasny", "source": "balyasny",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Workable ("account" is the slug in apply.workable.com/<account>):
{"name": "Caxton Associates", "source": "workable", "account": "caxton",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# SAP SuccessFactors career site ("site" is the path segment in https://<host>/<site>/search/):
{"name": "Nomura", "source": "successfactors", "host": "careers.nomura.com", "site": "Nomura",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Citadel / Citadel Securities (Cloudflare-protected; loaded in a headless browser):
{"name": "Citadel Securities", "source": "citadel", "domain": "www.citadelsecurities.com",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Workday (wd1 subdomain — default):
{"name": "BlackRock", "source": "workday", "tenant": "blackrock", "board": "BlackRock_Professional",
 "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}

# Workday (wd3 subdomain — some banks use wd3 instead of wd1):
{"name": "Barclays", "source": "workday", "tenant": "barclays", "board": "External_Career_Site_Barclays",
 "wd": "wd3", "local_allowlist": TITLE_TERMS, "local_blocklist": TITLE_BLOCKLIST}
```

The `"wd"` key is optional and defaults to `"wd1"`. Set it to `"wd3"` (or `"wd5"`) when the company's Workday subdomain differs — check the company's careers URL to determine which subdomain they use.

The `"location_aliases"` key is an optional list of extra location strings to union with the primary `LOCATION_FILTER` when discovering Workday facet IDs. Use it when a company posts roles under a campus or district name that does not contain your primary city string (e.g. `"location_aliases": ["canary wharf"]` for a firm whose London postings appear under "Canary Wharf, 1 Churchill Place").

If a source fails during a scan — wrong board slug (404), the site blocking the CI runner (403/429), a missing config key, or an unknown `"source"` type — the digest email lists it under **Source Issues** with a `[N SOURCE ISSUE(S)]` subject prefix, and the GitHub Actions run shows it as a warning annotation. This applies to every company automatically, including newly added ones.

---

## Manual run

### Scan mode (default)

Fetches new jobs from all configured sources, assesses them, logs to Google Sheets, and sends a summary email.

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...
export GOOGLE_SERVICE_ACCOUNT_JSON=$(cat service-account.json)
export GMAIL_APP_PASSWORD=...
export SHEET_ID=...
python main.py
```

### File mode

Assess a single JD (or a directory of JDs) against your profile without writing to Sheets or sending email. Prints results to stdout.

```bash
python main.py --file path/to/job.pdf
python main.py --file path/to/jds/          # all supported files in a directory
python main.py --file https://docs.google.com/...  # Google Doc URL
python main.py --file https://...           # SharePoint / direct download link
```

Supported formats: PDF, DOCX, XLSX, TXT.

Optionally override the Google Sheets profile with a local plain-text file:

```bash
python main.py --file job.pdf --profile my_profile.txt
```

### Re-assess failed rows

When an assessment fails (fit score 0, recommendation "Manual review needed" — flagged in the digest email with `[N ASSESS FAILED]`), re-run it against the Jobs tab. A role whose job description couldn't be fetched lands here too, with Reasoning starting `[EMPTY JD]`: it is never sent to the model, since it would be scored on its title alone.

```bash
python -m scripts.reassess_failed            # re-assess and update rows in place
python -m scripts.reassess_failed --dry-run  # fetch + assess, print results, no sheet writes
```

For each failed row it re-fetches the JD from the URL, re-assesses it, and overwrites the assessment columns. Postings that have since closed (HTTP 404/410, or "no longer accepting applications"-style page text) are marked `Closed` without an API call. If a site blocks the request (HTTP 403, 429 or 5xx — e.g. eFC rate-limiting) the row is left untouched and listed under "Site blocked the request"; re-run later. Rows whose JD still can't be fetched are likewise left as-is and listed at the end. Safe to re-run at any time. Needs `ANTHROPIC_API_KEY`, `GOOGLE_SERVICE_ACCOUNT_JSON` and `SHEET_ID`. Note `--dry-run` still calls the Claude API.

---

## Project structure

```
role-fit-radar/
├── config.py                    # All configuration — version controlled
├── main.py                      # Orchestrator (scan mode + --file mode)
├── assessor.py                  # Claude API fit assessment
├── sheets.py                    # Google Sheets read/write
├── gmail.py                     # Email summary via SMTP
├── sources/
│   ├── greenhouse.py            # Greenhouse API fetcher
│   ├── gmail_linkedin.py        # LinkedIn jobs via Gmail digest emails
│   ├── efinancialcareers.py     # eFinancialCareers scraper
│   ├── ashby.py                 # Ashby ATS fetcher
│   ├── eightfold.py             # Eightfold AI job board fetcher
│   ├── workday.py               # Workday CXS API fetcher
│   ├── higher.py                # Goldman Sachs (higher.gs.com) GraphQL fetcher
│   ├── oracle_hcm.py            # Oracle HCM Cloud career site fetcher
│   ├── google_careers.py        # Google Careers (DeepMind etc.) page-embedded data fetcher
│   ├── balyasny.py              # Balyasny careers site (Salesforce Aura Apex) fetcher
│   ├── workable.py              # Workable job board API fetcher (Caxton etc.)
│   ├── successfactors.py        # SAP SuccessFactors career site fetcher (Nomura etc.)
│   ├── citadel.py               # Citadel / Citadel Securities careers fetcher (headless browser)
│   ├── filters.py               # Shared title-relevance logic
│   ├── file_mode.py             # File/URL loader for --file mode
│   └── scraper.py               # Playwright scraper stub (future)
├── scripts/
│   └── reassess_failed.py       # Re-assess "Manual review needed" rows in place
├── tests/
│   ├── conftest.py              # Shared fixtures
│   ├── test_assessor.py
│   ├── test_greenhouse.py
│   ├── test_gmail_linkedin.py
│   ├── test_efinancialcareers.py
│   ├── test_ashby.py
│   ├── test_eightfold.py
│   ├── test_workday.py
│   ├── test_higher.py
│   ├── test_oracle_hcm.py
│   ├── test_google_careers.py
│   ├── test_balyasny.py
│   ├── test_workable.py
│   ├── test_successfactors.py
│   ├── test_citadel.py
│   ├── test_main_dedup.py
│   ├── test_main_source_issues.py
│   ├── test_sheets.py
│   ├── test_file_mode.py
│   └── test_reassess_failed.py
├── requirements.txt
└── .github/workflows/scan.yml   # GitHub Actions cron (daily 5pm UTC)
```

# Role Fit Radar — Codebase Guide

## Architecture

Scan pipeline: `main.py` orchestrates sources → assessor → sheets → email.

- **Sources** (`sources/`): one module per integration type. Each exposes `fetch_jobs(...)` returning `list[dict]` with keys `title, url, location, department, content`.
- **Filters** (`sources/filters.py`): shared title-relevance logic used by every source.
- **Config** (`config.py`): all tunable constants. Not version-controlled (contains secrets via env vars). See `config.example.py` for the template.

## Rules for adding a new source

1. Implement `fetch_jobs(...)` returning the standard dict shape above.
2. **Call `passes_local_filter(title, allowlist, blocklist)` from `sources.filters` before yielding a job.** Pass the `allowlist` and `blocklist` received from the caller (populated by `main.py` from the company's `local_allowlist`/`local_blocklist` config keys). Do this before fetching job content (Phase 2 / detail calls) to avoid wasted HTTP requests.
3. Respect `seen_urls`: skip URL-fetch and content-fetch for any URL already in the set.
4. Register the source in `main.py` dispatch and add an entry to `COMPANIES` in `config.py`.
5. Add tests covering: location match, title filter pass, title filter reject (irrelevant), title filter reject (blocklist), seen-URL skip, HTTP error, and required fields.
6. **Log every failure at `logger.warning` or `logger.error`, never `info`/`debug` or a bare `except: pass`.** `main.py` collects every WARNING+ record emitted during a fetch (any logger name) and lists it under "Source Issues" in the digest email (subject prefix `[N SOURCE ISSUE(S)]`) and as a GitHub Actions annotation. No per-source registration is needed — but a failure logged below WARNING is invisible. Conversely, don't log routine outcomes (e.g. "0 new") at WARNING.

## Title filtering

`TITLE_TERMS` (allowlist) and `TITLE_BLOCKLIST` (denylist) in `config.py` are the canonical filter lists. Each company entry in `COMPANIES` declares `local_allowlist` and `local_blocklist`; `main.py` passes these to `fetch_jobs(..., allowlist=..., blocklist=...)`. Sources call `passes_local_filter(title, allowlist, blocklist)` from `sources/filters.py`.

- **Broad-fetch sources** (Greenhouse, Ashby, Workday, Eightfold, Google Careers, Balyasny, Workable, SuccessFactors, Citadel): set `local_allowlist=TITLE_TERMS` to filter titles locally after fetching all company jobs. For Eightfold boards protected by PCSX auth (e.g. Citi), also set `"use_playwright": True` — this makes the source navigate the careers page first to establish a browser session before making API calls.
- **Keyword-search sources** (eFC): set `search_terms=TITLE_TERMS` **and** `local_allowlist=TITLE_TERMS` — the site's search is fuzzy (searching "ai" returns 'retail', 'training'…), so the local whole-word check is what keeps results precise. Keyword-search sources must pass search terms through `search_keywords()` from `sources.filters`, which strips whole-word padding (`" ai "` → `"ai"`) before it reaches a URL or API.
- **LinkedIn email alerts** (`linkedin_email`): set `local_allowlist=frozenset()` and `local_blocklist=TITLE_BLOCKLIST` — the alerts are keyword searches the user set up on LinkedIn, so only the blocklist is applied: to the email card's title before the description fetch, and again to the posting's own title after it. With no lists in the config entry, the source defaults to exactly this.
- **AI firms** (Anthropic, DeepMind, OpenAI): set `local_allowlist=frozenset()` to receive all roles — job titles at AI companies don't match the finance-oriented `TITLE_TERMS`. Don't add blocklist terms that fire on AI vocabulary ('training', 'GenAI', 'MLOps'); per the user's profile, AI roles go to the assessor.

### Term syntax (allowlist and blocklist)

Any non-alphanumeric character in a title counts as a word boundary, so `AI,` `(AI)` `AI/ML` `Pre-Training` split into words exactly as spaces do.

- **Plain** (`"quant"`): substring anywhere — `"quant"` matches "Quantitative".
- **Space-padded** (`" ai "`): whole word only — matches "Head of AI, Trading", not "Retail" / "Training" / "GenAI". Use this for short acronyms (`" ai "`, `" ml "`) and for words that are prefixes of unrelated words (`" intern "` so "Internal" / "International" pass; list `" interns "` / `"internship"` separately).
- **Glob-wrapped** (`"*ai*"`, blocklist only): blocks when the term appears solely *inside* larger words. Prefer whole-word allowlist terms instead: a glob also blocks titles that matched the allowlist for an unrelated reason (e.g. `"*ai*"` blocks "Retail FX Trading Developer") and every AI-lab title mentioning "training".

Update `TITLE_TERMS` and `TITLE_BLOCKLIST` in `config.py` when the target role profile changes.

## Testing

```
pytest                          # full suite
pytest tests/test_greenhouse.py # single file
```

Coverage gate is 90% and is configurable via `fail_under` in `pyproject.toml`. Run `pytest --cov` to check.

## Gates

### Before any agent handoff to user

1. Run the full test suite (`pytest`) — all tests must pass.

### Before any commit or push

Spawn the `pre-commit` subagent immediately after staging files — no intermediate commands, no summary to the user first. Only proceed to ask the user for commit and push approval if it reports **Overall: PASS**. On approval, commit locally and then push to remote in the same step.

```
Agent(subagent_type="pre-commit", prompt="Run the pre-commit checklist.")
```

The agent runs: lint → auto-fix → full test suite → secrets scan → coverage check → documentation currency check.

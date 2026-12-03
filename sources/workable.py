# sources/workable.py
# Fetches jobs from a Workable job board (apply.workable.com/<account>), e.g. Caxton Associates.
# The endpoints are the ones the board's own page calls; no authentication.
#
# Two-phase approach:
#   Phase 1: POST /api/v3/accounts/<account>/jobs — job stubs (title, locations, department,
#            published date), 10 per page, paged with the response's nextPage token
#   Phase 2: GET /api/v2/accounts/<account>/jobs/<shortcode> — description and requirements
#            (HTML), for each new job only

import logging

import requests
from bs4 import BeautifulSoup

from config import JOB_CONTENT_MAX_CHARS, REQUEST_TIMEOUT_SECS, TITLE_TERMS, TITLE_BLOCKLIST
from sources.filters import passes_local_filter, explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])


WORKABLE_LIST_API = "https://apply.workable.com/api/v3/accounts/{account}/jobs"
WORKABLE_DETAIL_API = "https://apply.workable.com/api/v2/accounts/{account}/jobs/{shortcode}"
WORKABLE_JOB_URL = "https://apply.workable.com/{account}/j/{shortcode}/"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
}

_EMPTY_SEARCH = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
_MAX_PAGES = 50  # 500 jobs — a safety stop in case nextPage never runs out

# Detail fields in the order the board shows them; the first has no heading of its own.
_DETAIL_SECTIONS = (("description", ""), ("requirements", "Requirements"), ("benefits", "Benefits"))


def fetch_jobs(account: str, location_filter: str, seen_urls: set | None = None, *, allowlist: frozenset = TITLE_TERMS, blocklist: frozenset = TITLE_BLOCKLIST) -> list[dict]:
    """
    Fetch new jobs from a Workable board, filtered by location.

    Args:
        account:         Workable account slug, as in apply.workable.com/<account> e.g. "caxton"
        location_filter: String to match against the job's locations e.g. "London"
        seen_urls:       URLs already recorded; descriptions skipped for these

    Returns:
        List of job dicts with keys: title, url, location, department, content, first_published
    """
    if seen_urls is None:
        seen_urls = set()

    candidates = []
    debug_fetched: list[str] = []
    debug_blocked: list[tuple[str, str]] = []
    debug_kept: list[str] = []
    seen_count = 0
    for stub in _fetch_stubs(account):
        job = _parse_stub(account, stub)
        if job is None:
            continue
        if location_filter.lower() not in job["location"].lower():
            continue
        title = job["title"]
        debug_fetched.append(title)
        if not passes_local_filter(title, allowlist, blocklist):
            debug_blocked.append((title, explain_filter_result(title, allowlist, blocklist)))
            continue
        debug_kept.append(title)
        if job["url"] in seen_urls:
            seen_count += 1
            continue
        candidates.append(job)

    results = []
    for job in candidates:
        job["content"] = _fetch_content(account, job.pop("shortcode"), job["title"])
        results.append(job)

    log_filter_debug(logger, debug_fetched, debug_blocked, debug_kept,
                     total=len(debug_fetched), seen=seen_count, new=len(results))
    return results


def _fetch_stubs(account: str) -> list[dict]:
    """Page through the job list; a failed page ends paging but keeps earlier pages' stubs."""
    url = WORKABLE_LIST_API.format(account=account)
    stubs: list[dict] = []
    token = None
    for page in range(1, _MAX_PAGES + 1):
        body = dict(_EMPTY_SEARCH, **({"token": token} if token else {}))
        try:
            resp = requests.post(url, json=body, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            logger.error(f"Failed to fetch job list page {page} for '{account}': {e}")
            return stubs
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            logger.error(f"Unexpected job list shape for '{account}' on page {page} — the API may have changed")
            return stubs
        stubs.extend(results)
        token = data.get("nextPage")
        if not token or not results:
            return stubs
    logger.warning(f"Stopped after {_MAX_PAGES} pages for '{account}' — results may be incomplete")
    return stubs


def _parse_stub(account: str, stub: dict) -> dict | None:
    """Convert one list entry into a job dict; None (with a warning) if malformed."""
    try:
        shortcode = stub["shortcode"]
        title = (stub.get("title") or "").strip()
        if not shortcode or not title:
            raise ValueError("missing shortcode or title")
        return {
            "shortcode":       shortcode,
            "title":           title,
            "url":             WORKABLE_JOB_URL.format(account=account, shortcode=shortcode),
            "location":        "; ".join(_locations(stub)),
            "department":      ", ".join(d for d in stub.get("department") or [] if d),
            "first_published": (stub.get("published") or "")[:10] or None,
        }
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        logger.warning(f"Skipping unparseable job record ({type(e).__name__}: {e}) — field layout may have changed")
        return None


def _locations(stub: dict) -> list[str]:
    """Every visible location as 'City, Country', in order, without repeats; 'Remote' if flagged so."""
    places = [loc for loc in stub.get("locations") or [] if not loc.get("hidden")] or [stub.get("location") or {}]
    names: list[str] = []
    for loc in places:
        name = ", ".join(part for part in (loc.get("city"), loc.get("country")) if part)
        if name and name not in names:
            names.append(name)
    if stub.get("remote") and "Remote" not in names:
        names.append("Remote")
    return names


def _fetch_content(account: str, shortcode: str, title: str) -> str:
    """Fetch the description, requirements and benefits as text; '' (with an error logged) on failure."""
    url = WORKABLE_DETAIL_API.format(account=account, shortcode=shortcode)
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
        resp.raise_for_status()
        detail = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.error(f"Failed to fetch description for '{title}': {e}")
        return ""
    if not isinstance(detail, dict):
        logger.error(f"Unexpected description shape for '{title}' — the API may have changed")
        return ""
    parts = []
    for field, heading in _DETAIL_SECTIONS:
        text = _strip_html(detail.get(field) or "")
        if text:
            parts.append(f"{heading}\n{text}" if heading else text)
    if not parts:
        logger.warning(f"No description returned for '{title}'")
    return "\n\n".join(parts)[:JOB_CONTENT_MAX_CHARS]


def _strip_html(raw: str) -> str:
    return BeautifulSoup(raw, "html.parser").get_text(separator="\n", strip=True)

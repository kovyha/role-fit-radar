# sources/successfactors.py
# Fetches jobs from an SAP SuccessFactors career site (Career Site Builder), e.g. Nomura at
# careers.nomura.com/Nomura. The pages are server-rendered HTML; no API key or browser needed.
#
# Two-phase approach:
#   Phase 1: GET /<site>/search/?q=&locationsearch=<location>&startrow=N — a results table of up
#            to 100 rows per page (title, link, location, division), paged by startrow until the
#            "Results a – b of N" label's total is reached
#   Phase 2: GET each new job's page — the description ([itemprop=description]) and posting date

import logging
import re
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from config import JOB_CONTENT_MAX_CHARS, REQUEST_TIMEOUT_SECS, TITLE_TERMS, TITLE_BLOCKLIST
from sources.filters import passes_local_filter, explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])


_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
}

_MAX_PAGES = 20  # 2,000 rows — a safety stop in case the total is ever wrong
_TOTAL = re.compile(r"of\s+([\d,]+)")
_NO_RESULTS = re.compile(r"returned no results", re.IGNORECASE)

# The results table's division column is "facility" on some sites and "department" on others.
_DEPARTMENT_SELECTORS = (".colFacility .jobFacility", ".colDepartment .jobDepartment", ".jobFacility", ".jobDepartment")


def fetch_jobs(host: str, site: str, location_filter: str, seen_urls: set | None = None, *, allowlist: frozenset = TITLE_TERMS, blocklist: frozenset = TITLE_BLOCKLIST) -> list[dict]:
    """
    Fetch new jobs from a SuccessFactors career site, filtered by location.

    Args:
        host:            Career site host e.g. "careers.nomura.com"
        site:            The site's path segment e.g. "Nomura" (as in /Nomura/search/)
        location_filter: Location searched for, and matched against each job's location e.g. "London"
        seen_urls:       URLs already recorded; descriptions skipped for these

    Returns:
        List of job dicts with keys: title, url, location, department, content, first_published
    """
    if seen_urls is None:
        seen_urls = set()
    base = f"https://{host}"

    candidates = []
    debug_fetched: list[str] = []
    debug_blocked: list[tuple[str, str]] = []
    debug_kept: list[str] = []
    seen_count = 0
    for job in _fetch_rows(base, site, location_filter):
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
        job["content"], job["first_published"] = _fetch_detail(job["url"], job["title"])
        results.append(job)

    log_filter_debug(logger, debug_fetched, debug_blocked, debug_kept,
                     total=len(debug_fetched), seen=seen_count, new=len(results))
    return results


def _fetch_rows(base: str, site: str, location_filter: str) -> list[dict]:
    """Page through the search results; a failed page ends paging but keeps earlier rows."""
    url = f"{base}/{site}/search/"
    jobs: list[dict] = []
    start = 0
    for page in range(1, _MAX_PAGES + 1):
        try:
            resp = requests.get(url, params={"q": "", "locationsearch": location_filter, "startrow": start},
                                headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.error(f"Failed to fetch results page {page}: {e}")
            return jobs
        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select("tr.data-row")
        if not rows:
            # A search with no matches says so; a page with neither rows nor that message is not a results page.
            if page == 1 and not soup.find(string=_NO_RESULTS):
                logger.error(f"No results table on {resp.url} — page layout changed or the request was blocked")
            return jobs
        jobs.extend(job for job in (_parse_row(base, row) for row in rows) if job)
        start += len(rows)
        total = _results_total(soup)
        if total is None or start >= total:
            return jobs
    logger.warning(f"Stopped after {_MAX_PAGES} pages — results may be incomplete")
    return jobs


def _results_total(soup: BeautifulSoup) -> int | None:
    """The N in 'Results 1 – 25 of N', or None if the label is missing (a single page)."""
    label = soup.select_one(".paginationLabel")
    m = _TOTAL.search(label.get_text(" ", strip=True)) if label else None
    return int(m.group(1).replace(",", "")) if m else None


def _parse_row(base: str, row) -> dict | None:
    """Convert one results-table row into a job dict; None (with a warning) if malformed."""
    link = row.select_one("a.jobTitle-link")
    title = link.get_text(" ", strip=True) if link else ""
    href = link.get("href") if link else None
    if not title or not href:
        logger.warning("Skipping a results row with no job title link — page layout may have changed")
        return None
    location = row.select_one(".colLocation .jobLocation") or row.select_one(".jobLocation")
    department = next((el for el in (row.select_one(s) for s in _DEPARTMENT_SELECTORS) if el), None)
    return {
        "title":      title,
        "url":        urljoin(base, href),
        "location":   _clean(location.get_text(" ", strip=True)) if location else "",
        "department": department.get_text(" ", strip=True) if department else "",
    }


def _fetch_detail(url: str, title: str) -> tuple[str, str | None]:
    """Return (description text, 'YYYY-MM-DD' posting date or None); ('', None) with an error logged on failure."""
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f"Failed to fetch description for '{title}': {e}")
        return "", None
    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("[itemprop=description]") or soup.select_one(".jobdescription")
    content = body.get_text(separator="\n", strip=True)[:JOB_CONTENT_MAX_CHARS] if body else ""
    if not content:
        logger.warning(f"No description found for '{title}' — page layout may have changed")
    posted = soup.select_one("[itemprop=datePosted]")
    return content, _posted_date(posted.get("content") or posted.get_text(strip=True)) if posted else None


def _posted_date(raw: str) -> str | None:
    """'Wed Sep 16 07:00:00 UTC 2026' (or an ISO date) → '2026-09-16'; None if unrecognised."""
    raw = (raw or "").strip()
    for fmt in ("%a %b %d %H:%M:%S %Z %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw if fmt != "%Y-%m-%d" else raw[:10], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()

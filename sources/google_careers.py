# sources/google_careers.py
# Fetches jobs from Google Careers (google.com/about/careers) for one Alphabet
# company — e.g. "DeepMind", which moved off Greenhouse onto this site.
#
# There is no public JSON API. The results page is server-rendered and embeds the
# full job records (including descriptions) in an AF_initDataCallback(...) script
# block, so one GET per 20-job page is all that's needed — no per-job detail calls.
# The server filters by company and location; pages are fetched until `total` is
# reached.
#
# Records are positional arrays, not keyed objects. Field indices used here:
#   [0] job id   [1] title   [3] responsibilities (html)   [4] qualifications (html)
#   [9] locations [[display, ...], ...]   [10] about the job (html)   [12] [created_epoch_s, ns]

import html as html_lib
import json
import logging
import re
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

from config import JOB_CONTENT_MAX_CHARS, REQUEST_TIMEOUT_SECS, TITLE_TERMS, TITLE_BLOCKLIST
from sources.filters import passes_local_filter, explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])


GOOGLE_CAREERS_RESULTS_URL = "https://www.google.com/about/careers/applications/jobs/results"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
}

_MAX_PAGES = 25  # 500 jobs — a safety stop in case `total` is ever missing or wrong

_DATA_CALLBACK = re.compile(r"AF_initDataCallback\(\{[^{}]*?\bdata:")


def fetch_jobs(org: str, location_filter: str, seen_urls: set | None = None, *, allowlist: frozenset = TITLE_TERMS, blocklist: frozenset = TITLE_BLOCKLIST) -> list[dict]:
    """
    Fetch new jobs for one company from Google Careers, filtered by location.

    Args:
        org:             Company name as Google Careers' `company` filter expects it e.g. "DeepMind"
        location_filter: String to match against job locations e.g. "London"
        seen_urls:       URLs already recorded; these are skipped

    Returns:
        List of job dicts with keys: title, url, location, department, content, first_published
    """
    if seen_urls is None:
        seen_urls = set()

    debug_fetched: list[str] = []
    debug_blocked: list[tuple[str, str]] = []
    debug_kept: list[str] = []
    seen_count = 0
    results = []

    fetched = 0
    for page in range(1, _MAX_PAGES + 1):
        payload = _fetch_page(org, location_filter, page)
        if payload is None:
            break  # error already logged; keep whatever earlier pages produced
        entries, total = payload
        if not entries:
            break

        for entry in entries:
            job = _parse_entry(entry)
            if job is None:
                continue
            if not any(location_filter.lower() in loc.lower() for loc in job["locations"]):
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
            results.append({
                "title":           title,
                "url":             job["url"],
                "location":        "; ".join(job["locations"]),
                "department":      "",
                "content":         job["content"],
                "first_published": job["first_published"],
            })

        fetched += len(entries)
        if fetched >= total:
            break
        time.sleep(1)  # pace page requests — be polite to google.com from shared CI IPs
    else:
        logger.warning(f"Stopped after {_MAX_PAGES} pages for '{org}' — results may be incomplete")

    log_filter_debug(logger, debug_fetched, debug_blocked, debug_kept,
                     total=len(debug_fetched), seen=seen_count, new=len(results))
    return results


def _fetch_page(org: str, location_filter: str, page: int) -> tuple[list, int] | None:
    """GET one results page; return (job entries, total matching jobs) or None on failure."""
    params = {"company": org, "location": location_filter, "page": page}
    try:
        resp = requests.get(GOOGLE_CAREERS_RESULTS_URL, params=params, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f"Failed to fetch page {page}: {e}")
        return None

    payload = _extract_results(resp.text)
    if payload is None:
        logger.error(f"No job data found on page {page} ({resp.url}) — page layout changed or the request was blocked")
    return payload


def _extract_results(page_html: str) -> tuple[list, int] | None:
    """Find the embedded job-results block; return (entries, total) or None if absent.

    The page carries several AF_initDataCallback blocks (e.g. the company list). The
    results block is identified by shape, not by its 'ds:N' key, which isn't stable:
    [entries | None, None, total: int, page_size: int].
    """
    decoder = json.JSONDecoder()
    for m in _DATA_CALLBACK.finditer(page_html):
        try:
            data, _ = decoder.raw_decode(page_html, m.end())
        except json.JSONDecodeError:
            continue
        if (
            isinstance(data, list)
            and len(data) >= 3
            and (data[0] is None or isinstance(data[0], list))
            and isinstance(data[2], int)
        ):
            return (data[0] or [], data[2])
    return None


def _parse_entry(entry: list) -> dict | None:
    """Convert one positional job record into a dict; None (with a warning) if malformed."""
    try:
        job_id = entry[0]
        title = entry[1]
        if not job_id or not title:
            raise ValueError("missing id or title")
        locations = [loc[0] for loc in (entry[9] or []) if loc and loc[0]]
        sections = [
            ("Qualifications", _html_field(entry, 4)),
            ("About the job", _html_field(entry, 10)),
            ("Responsibilities", _html_field(entry, 3)),
        ]
        content = "\n\n".join(f"{name}\n{_strip_html(body)}" for name, body in sections if body)
        return {
            "title":           title,
            "url":             f"{GOOGLE_CAREERS_RESULTS_URL}/{job_id}",
            "locations":       locations,
            "content":         content[:JOB_CONTENT_MAX_CHARS],
            "first_published": _epoch_to_date(entry[12] if len(entry) > 12 else None),
        }
    except (IndexError, TypeError, ValueError) as e:
        logger.warning(f"Skipping unparseable job record ({type(e).__name__}: {e}) — field layout may have changed")
        return None


def _html_field(entry: list, idx: int) -> str:
    """Rich-text fields are [None, html]; return the html or ''."""
    field = entry[idx] if len(entry) > idx else None
    if isinstance(field, list) and len(field) > 1 and isinstance(field[1], str):
        return field[1]
    return ""


def _epoch_to_date(ts) -> str | None:
    """[seconds, nanos] → 'YYYY-MM-DD' (UTC), or None if absent."""
    if isinstance(ts, list) and ts and isinstance(ts[0], (int, float)):
        return datetime.fromtimestamp(ts[0], tz=timezone.utc).date().isoformat()
    return None


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    return BeautifulSoup(html_lib.unescape(raw), "html.parser").get_text(separator="\n", strip=True)

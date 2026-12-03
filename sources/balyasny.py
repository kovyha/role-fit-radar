# sources/balyasny.py
# Fetches jobs from Balyasny Asset Management's careers site, bambusdev.my.site.com
# (the "See open roles" link on bamfunds.com/careers).
#
# The site is a Salesforce Experience Cloud (Aura) community with no ATS behind it:
# the job list and descriptions come from the site's own Apex controllers, which a
# guest can call through the Aura endpoint. A minimal aura.context is accepted, so
# there is no page bootstrap, session or token to keep in step with Salesforce releases.
#
# Two-phase approach:
#   Phase 1: BamJobRequisitionInfoDataService.searchJobRequisitions — every open role in one
#            call (title, department, requisition number, locations, "Posted N Days Ago")
#   Phase 2: rolePage.getDescription(req=<record Id>) — the description, for each new role only
#
# A role lists one or more positions, each with a primary location and optional extra
# locations; the location filter matches any of them ("New York, London" passes for London).

import json
import logging
import re
from datetime import date, timedelta
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from config import JOB_CONTENT_MAX_CHARS, REQUEST_TIMEOUT_SECS, TITLE_TERMS, TITLE_BLOCKLIST
from sources.filters import passes_local_filter, explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])


BALYASNY_SITE = "https://bambusdev.my.site.com"
BALYASNY_AURA_URL = f"{BALYASNY_SITE}/s/sfsites/aura"
BALYASNY_DETAIL_URL = BALYASNY_SITE + "/s/details?jobReq={slug}"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
}

_AURA_CONTEXT = json.dumps({"mode": "PROD", "app": "siteforce:communityApp"})
_ACTION_ID = "1;a"

# The site's own search call, with every filter left empty: all open roles.
_SEARCH_PARAMS = {
    "isVendorPortal": False,
    "site": "BAM Website",
    "searchKey": "",
    "locationFilters": [],
    "departmentFilter": [],
    "availableLocations": [],
    "experienceLevelFilter": [],
}

_DAYS_AGO = re.compile(r"(\d+)\+?\s+days?\s+ago", re.IGNORECASE)


class _AuraError(Exception):
    """The Aura endpoint answered, but not with a successful action result."""


def fetch_jobs(location_filter: str, seen_urls: set | None = None, *, allowlist: frozenset = TITLE_TERMS, blocklist: frozenset = TITLE_BLOCKLIST) -> list[dict]:
    """
    Fetch new jobs from the Balyasny careers site, filtered by location.

    Phase 1 fetches every open role in one call. Phase 2 fetches the description
    for each role not already in seen_urls.

    Args:
        location_filter: String to match against the role's locations e.g. "London"
        seen_urls:       URLs already recorded; descriptions skipped for these

    Returns:
        List of job dicts with keys: title, url, location, department, content, first_published
    """
    if seen_urls is None:
        seen_urls = set()

    try:
        records = _apex("BamJobRequisitionInfoDataService", "searchJobRequisitions", _SEARCH_PARAMS)
    except (requests.RequestException, ValueError, _AuraError) as e:
        logger.error(f"Failed to fetch the job list: {e}")
        return []
    if not isinstance(records, list):
        logger.error(f"Unexpected job list shape ({type(records).__name__}) — the site's API may have changed")
        return []

    today = date.today()
    candidates = []
    debug_fetched: list[str] = []
    debug_blocked: list[tuple[str, str]] = []
    debug_kept: list[str] = []
    seen_count = 0
    for record in records:
        job = _parse_record(record, today)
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
        job["content"] = _fetch_content(job.pop("id"), job["title"])
        results.append(job)

    log_filter_debug(logger, debug_fetched, debug_blocked, debug_kept,
                     total=len(debug_fetched), seen=seen_count, new=len(results))
    return results


def _apex(classname: str, method: str, params: dict):
    """Call one of the site's Apex methods as a guest; return its result.

    Raises requests.RequestException on HTTP failure, ValueError on a non-JSON body
    (Aura answers some errors as text), and _AuraError when the action itself failed.
    """
    message = {"actions": [{
        "id": _ACTION_ID,
        "descriptor": "aura://ApexActionController/ACTION$execute",
        "callingDescriptor": "UNKNOWN",
        "params": {"namespace": "", "classname": classname, "method": method,
                   "params": params, "cacheable": False, "isContinuation": False},
    }]}
    resp = requests.post(
        BALYASNY_AURA_URL,
        params={"r": "1", "aura.ApexAction.execute": "1"},
        data={"message": json.dumps(message), "aura.context": _AURA_CONTEXT,
              "aura.pageURI": "/s/", "aura.token": "null"},
        headers=_HEADERS,
        timeout=REQUEST_TIMEOUT_SECS,
    )
    resp.raise_for_status()
    body = resp.json()
    # Other actions can ride along (e.g. a "page has changes since the last refresh" notice); find ours.
    actions = body.get("actions") if isinstance(body, dict) else None
    action = next((a for a in actions or [] if isinstance(a, dict) and a.get("id") == _ACTION_ID), None)
    if action is None:
        raise _AuraError(f"{classname}.{method}: no result in the response")
    if action.get("state") != "SUCCESS":
        errors = "; ".join(e.get("message", "") for e in action.get("error") or [] if isinstance(e, dict))
        raise _AuraError(f"{classname}.{method} returned {action.get('state')}" + (f": {errors}" if errors else ""))
    return (action.get("returnValue") or {}).get("returnValue")


def _parse_record(record: dict, today: date) -> dict | None:
    """Convert one job requisition record into a job dict; None (with a warning) if malformed."""
    try:
        record_id = record["Id"]
        title = (record.get("Publish_Title__c") or record.get("Name") or "").strip()
        slug = record["Job_Req_Title_in_URL__c"]
        req_number = record["Requisition_Number__c"]
        if not (record_id and title and slug and req_number):
            raise ValueError("missing id, title, URL slug or requisition number")
        return {
            "id":              record_id,
            "title":           title,
            "url":             BALYASNY_DETAIL_URL.format(slug=quote(f"{slug}_{req_number}")),
            "location":        ", ".join(_locations(record)),
            "department":      record.get("Department__c") or "",
            "first_published": _posted_date(record.get("Posted_Ago__c"), today),
        }
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        logger.warning(f"Skipping unparseable job record ({type(e).__name__}: {e}) — field layout may have changed")
        return None


def _locations(record: dict) -> list[str]:
    """Every location the role lists, in order, without repeats."""
    names: list[str] = []
    for position in record.get("Job_Requisition_Positions__r") or []:
        extras = position.get("Job_Requisition_Position_Locations__r") or []
        for loc in [position.get("Location__r")] + [e.get("Location__r") for e in extras]:
            name = ((loc or {}).get("External_Name__c") or "").strip()
            if name and name not in names:
                names.append(name)
    return names


def _posted_date(posted_ago: str | None, today: date) -> str | None:
    """'Posted Today' / 'Posted Yesterday' / 'Posted 20 Days Ago' → 'YYYY-MM-DD', or None if unrecognised."""
    text = (posted_ago or "").lower()
    if "today" in text:
        return today.isoformat()
    if "yesterday" in text:
        return (today - timedelta(days=1)).isoformat()
    m = _DAYS_AGO.search(text)
    if m:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    return None


def _fetch_content(record_id: str, title: str) -> str:
    """Fetch and clean the description for one role; '' (with an error logged) on failure."""
    try:
        result = _apex("rolePage", "getDescription", {"req": record_id})
    except (requests.RequestException, ValueError, _AuraError) as e:
        logger.error(f"Failed to fetch description for '{title}': {e}")
        return ""
    description = result.get("Description__c") if isinstance(result, dict) else None
    if not description:
        logger.warning(f"No description returned for '{title}'")
        return ""
    return _strip_html(description)[:JOB_CONTENT_MAX_CHARS]


def _strip_html(raw: str) -> str:
    # Descriptions are ordinary HTML (entities such as &amp; inside tags); BeautifulSoup decodes them.
    return BeautifulSoup(raw, "html.parser").get_text(separator="\n", strip=True)

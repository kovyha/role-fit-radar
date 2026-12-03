# sources/citadel.py
# Fetches jobs from the careers sites of Citadel (www.citadel.com) and Citadel Securities
# (www.citadelsecurities.com), which share one site design.
#
# Both sit behind Cloudflare, which refuses plain HTTP requests (403), so a headless browser
# loads the listing. A background check on that page then marks the browser session (its
# cookies) as automated, and every later request from the session — a fetch() or a click
# through to a role — gets a challenge a headless browser does not pass. So each role's page is
# loaded in a fresh session of its own (browser.new_page() opens one), which is let through.
# The browser's own user agent is sent, minus "Headless", so its claimed version and platform
# match the real ones — a mismatch makes Cloudflare stricter.
#
# Two-phase approach:
#   Phase 1: /careers/open-opportunities/ — every open role, 10 cards per page. Paging is
#            client-side: the "Next page" button is clicked until it is disabled. A card holds
#            the title (h3) and locations (p). The location filter is applied here rather than
#            through the site's own filter, so a city slug the site doesn't know can't silently
#            empty the list. The collected count is checked against the page's "Viewing N of M".
#   Phase 2: /careers/details/<slug>/ — each new role's page, loaded 1 s apart, each in a fresh
#            session: the description text (main[data-career-details]) and datePosted from its
#            JobPosting JSON-LD block.

import asyncio
import json
import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright

from config import (
    JOB_CONTENT_MAX_CHARS, PLAYWRIGHT_PAGE_TIMEOUT_MS, PLAYWRIGHT_SELECTOR_TIMEOUT_MS,
    PLAYWRIGHT_FALLBACK_WAIT_MS, TITLE_TERMS, TITLE_BLOCKLIST,
)
from sources.filters import passes_local_filter, explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])


LISTING_PATH = "/careers/open-opportunities/"

_CARD = "[data-careers-listing-list] a[data-career-card]"  # the listing's cards, not the featured carousel's
_NEXT = "[data-pagination-nav-button=next]"
_COUNT = "[data-careers-listing-count]"
_DETAIL = "main[data-career-details]"
# True once the listing's first card is no longer the one shown before "Next page" was clicked.
_PAGE_TURNED = "([sel, href]) => { const a = document.querySelector(sel); return !!a && a.href !== href; }"
_CHALLENGE_MARKER = "Just a moment"  # Cloudflare's interstitial page title

_MAX_PAGES = 50  # 500 roles — a safety stop in case the Next button never disables
_PAGE_TURN_ATTEMPTS = 2
_DETAIL_PACING_SECS = 1
_TOTAL = re.compile(r"of\s+(\d+)")


def fetch_jobs(domain: str, location_filter: str, seen_urls: set | None = None, *, allowlist: frozenset = TITLE_TERMS, blocklist: frozenset = TITLE_BLOCKLIST) -> list[dict]:
    """
    Fetch new jobs from a Citadel careers site, filtered by location.

    Args:
        domain:          Site host e.g. "www.citadel.com" or "www.citadelsecurities.com"
        location_filter: String to match against each role's locations e.g. "London"
        seen_urls:       URLs already recorded; their pages are not loaded

    Returns:
        List of job dicts with keys: title, url, location, department, content, first_published
    """
    return asyncio.run(_fetch_jobs_async(domain, location_filter, seen_urls or set(), allowlist, blocklist))


async def _fetch_jobs_async(domain: str, location_filter: str, seen_urls: set, allowlist: frozenset, blocklist: frozenset) -> list[dict]:
    base = f"https://{domain}"
    debug_fetched: list[str] = []
    debug_blocked: list[tuple[str, str]] = []
    debug_kept: list[str] = []
    seen_count = 0
    results = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            user_agent = await _genuine_user_agent(browser)
            cards = await _collect_cards(await browser.new_page(user_agent=user_agent), base)

            candidates = []
            for job in cards:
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

            # Once Cloudflare refuses one role page it refuses the rest: stop asking (more requests
            # only make it stricter) and list the remaining roles without a description.
            refused = None
            for i, job in enumerate(candidates):
                job["content"], job["first_published"] = "", None
                if not refused:
                    if i:
                        await asyncio.sleep(_DETAIL_PACING_SECS)
                    job["content"], job["first_published"], refused = await _fetch_detail(browser, user_agent, job["url"], job["title"])
                results.append(job)
            if refused:
                missing = sum(1 for job in results if not job["content"])
                logger.error(f"Role pages refused ({refused}) — {missing} role(s) listed without a description; open them in a browser")
        finally:
            await browser.close()

    log_filter_debug(logger, debug_fetched, debug_blocked, debug_kept,
                     total=len(debug_fetched), seen=seen_count, new=len(results))
    return results


async def _genuine_user_agent(browser) -> str:
    """The browser's own user agent with 'HeadlessChrome' changed to 'Chrome'."""
    page = await browser.new_page()
    try:
        return (await page.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
    finally:
        await page.close()


async def _collect_cards(page, base: str) -> list[dict]:
    """Load the listing and click through its pages; return every role card, or [] (error logged) if it won't load."""
    url = base + LISTING_PATH
    response = None
    try:
        response = await page.goto(url, wait_until="load", timeout=PLAYWRIGHT_PAGE_TIMEOUT_MS)
        await page.wait_for_selector(_CARD, timeout=PLAYWRIGHT_PAGE_TIMEOUT_MS)  # also waits out the challenge
        # The cards are server-rendered, so they show before the page's scripts attach the Next
        # button's handler and before Cloudflare's background check completes: let both finish.
        await page.wait_for_timeout(PLAYWRIGHT_FALLBACK_WAIT_MS)
    except Exception as e:  # Playwright raises its own error types; any of them means no listing
        logger.error(f"Job listing did not load at {url} ({type(e).__name__}; {await _page_state(page, response)}) — Cloudflare challenge not passed or page layout changed")
        return []

    cards: dict[str, dict] = {}
    for page_no in range(1, _MAX_PAGES + 1):
        html = await page.content()
        page_cards = _parse_cards(html, base)
        for card in page_cards:
            cards.setdefault(card["url"], card)
        next_button = page.locator(_NEXT).first
        if not await next_button.count() or not await next_button.is_enabled():
            break
        first = page_cards[0]["url"] if page_cards else ""
        if not await _turn_page(page, next_button, first):
            logger.warning(f"Listing did not move past page {page_no} — results may be incomplete")
            break
    else:
        logger.warning(f"Stopped after {_MAX_PAGES} pages — results may be incomplete")

    expected = _listing_total(html)
    if expected is not None and len(cards) < expected:
        logger.warning(f"Collected {len(cards)} of the {expected} listed roles — paging may have changed")
    return list(cards.values())


async def _page_state(page, response) -> str:
    """What the tab got, for an error message: the page load's HTTP status and the current page title."""
    status = f"HTTP {response.status}" if response else "no response"
    try:
        title = await page.title()
    except Exception:  # the page may be mid-navigation (a challenge reloading)
        title = "unknown"
    return f"{status}, page title '{title}'"


async def _turn_page(page, next_button, first_url: str) -> bool:
    """Click Next until the listing's first card changes (up to _PAGE_TURN_ATTEMPTS clicks); True if it did."""
    for _ in range(_PAGE_TURN_ATTEMPTS):
        await next_button.click()
        try:
            await page.wait_for_function(_PAGE_TURNED, arg=[_CARD, first_url], timeout=PLAYWRIGHT_SELECTOR_TIMEOUT_MS)
            return True
        except Exception:  # Playwright's TimeoutError: the click did not take; try again
            continue
    return False


def _parse_cards(html: str, base: str) -> list[dict]:
    """Every role card on one listing page, as job dicts without content."""
    jobs = []
    for card in BeautifulSoup(html, "html.parser").select(_CARD):
        heading = card.select_one("h3")
        title = heading.get_text(" ", strip=True) if heading else ""
        href = card.get("href")
        if not title or not href:
            logger.warning("Skipping a role card with no title or link — page layout may have changed")
            continue
        locations = card.select_one("p")
        jobs.append({
            "title":      title,
            "url":        urljoin(base, href),
            "location":   locations.get_text(" ", strip=True) if locations else "",
            "department": "",
        })
    return jobs


def _listing_total(html: str) -> int | None:
    """The M in the listing's 'Viewing N of M', or None if absent."""
    label = BeautifulSoup(html, "html.parser").select_one(_COUNT)
    m = _TOTAL.search(label.get_text(" ", strip=True)) if label else None
    return int(m.group(1)) if m else None


async def _fetch_detail(browser, user_agent: str, url: str, title: str) -> tuple[str, str | None, str | None]:
    """Load one role's page in a fresh browser session (closed afterwards).

    Returns (description, 'YYYY-MM-DD' or None, refusal). refusal names why the site refused the
    page (an HTTP status or Cloudflare's challenge) and is None otherwise; the caller reports it.
    Any other failure is logged here and returns ('', None, None).
    """
    page = await browser.new_page(user_agent=user_agent)
    try:
        response = await page.goto(url, wait_until="load", timeout=PLAYWRIGHT_PAGE_TIMEOUT_MS)
        if _CHALLENGE_MARKER in await page.title():
            try:  # a challenge that clears reloads into the role's page
                await page.wait_for_selector(_DETAIL, timeout=PLAYWRIGHT_PAGE_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                return "", None, "Cloudflare challenge"
        elif response and response.status != 200:
            return "", None, f"HTTP {response.status}"
        html = await page.content()
    except Exception as e:  # Playwright raises its own error types; any of them means no description
        logger.error(f"Failed to load the page for '{title}' ({type(e).__name__}: {e})")
        return "", None, None
    finally:
        await page.close()
    content, posted = _parse_detail(html)
    if not content:
        logger.warning(f"No description found for '{title}' — page layout may have changed")
    return content, posted, None


def _parse_detail(html: str) -> tuple[str, str | None]:
    """(description text, datePosted) from a role's page; the JSON-LD description is the fallback text."""
    soup = BeautifulSoup(html, "html.parser")
    posting = _job_posting(soup)
    main = soup.select_one(_DETAIL)
    if main:
        content = main.get_text(separator="\n", strip=True)
    else:
        content = BeautifulSoup(posting.get("description") or "", "html.parser").get_text(separator="\n", strip=True)
    posted = str(posting.get("datePosted") or "")[:10] or None
    return content[:JOB_CONTENT_MAX_CHARS], posted


def _job_posting(soup: BeautifulSoup) -> dict:
    """The page's schema.org JobPosting JSON-LD object, or {} if none parses."""
    for script in soup.select("script[type='application/ld+json']"):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return {}

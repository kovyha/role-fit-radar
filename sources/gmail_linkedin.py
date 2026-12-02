# gmail_linkedin.py
# Fetches LinkedIn job alerts from Gmail via IMAP and extracts job listings.
# Each email contains job cards; we parse them for URL, title, company and location
# (see _parse_email_for_jobs). For each new job, we fetch the full description from
# LinkedIn's public guest job API (plain HTTP, no login); its title, company and
# location replace the email's when present.
#
# LinkedIn rate-limits anonymous traffic with HTTP 429 (or its own 999). The public
# /jobs/view/ page answers a throttled request by redirecting to the login wall, so
# loading it in a browser silently produced empty descriptions. The guest API is a
# single request per job, and a 429 there is explicit, so we pace requests and
# retry with backoff.

import email
import email.message
from email.header import decode_header, make_header
import imaplib
import logging
import os
import re
import time

import requests
from bs4 import BeautifulSoup

from config import (
    LINKEDIN_LABEL, LINKEDIN_EMAIL_FROM, GMAIL_IMAP_HOST, LINKEDIN_TITLE_SUFFIXES,
    JOB_CONTENT_MAX_CHARS, REQUEST_TIMEOUT_SECS, TITLE_BLOCKLIST,
)
from sources.filters import explain_filter_result, log_filter_debug

logger = logging.getLogger(__name__.rsplit(".", 1)[-1])

_GUEST_JOB_API = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}
_CARD_SEPARATOR = " · "           # between company and location on a job card's second line
_PACE_SECS = 1                    # pause between description requests
_RETRY_DELAYS_SECS = (3, 10, 30)  # backoff before each retry of a throttled request
_RETRY_STATUSES = {429, 999, 500, 502, 503, 504}  # 999 = LinkedIn's anti-bot response


def fetch_jobs(seen_urls: set = None, *, allowlist: frozenset | None = None, blocklist: frozenset | None = None) -> list[dict]:
    """
    Fetch LinkedIn job alerts from Gmail, parse job listings, and fetch full descriptions.
    Pass seen_urls (from Google Sheet) to skip description fetches for known jobs.

    Titles are checked with passes-local-filter semantics. LinkedIn alerts are keyword searches
    the user set up on LinkedIn, so by default only the blocklist applies (allowlist None means
    no allowlist check; blocklist None means TITLE_BLOCKLIST). The email card's title is checked
    before the description fetch, and the posting's own title, which replaces it, after.

    Returns list of dicts: {title, url, location, department, content, company}
    """
    allowlist = frozenset() if allowlist is None else allowlist
    blocklist = TITLE_BLOCKLIST if blocklist is None else blocklist
    jobs = []

    try:
        # Step 1: Connect to Gmail IMAP
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, 993)
        gmail_user = (os.environ.get("GMAIL_USER") or os.environ.get("EMAIL_SENDER") or "").strip()
        # Google App Passwords are 16-char codes; Google displays them with spaces
        # ("xxxx xxxx xxxx xxxx") but IMAP needs them without — strip all spaces.
        gmail_password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()

        if not gmail_user or not gmail_password:
            logger.warning("Missing GMAIL_USER or GMAIL_APP_PASSWORD — skipping")
            return []

        mail.login(gmail_user, gmail_password)

        # Step 2: List available mailboxes to find the right label
        status, mailboxes = mail.list()
        if status != 'OK':
            logger.error("Could not list mailboxes")
            mail.close()
            mail.logout()
            return []

        # Find the JobSearch2026 label (could be [Gmail]/JobSearch2026 or just JobSearch2026)
        label_name = None
        for mailbox in mailboxes:
            mailbox_str = mailbox.decode('utf-8') if isinstance(mailbox, bytes) else mailbox
            if LINKEDIN_LABEL in mailbox_str:
                # Extract the label name from the mailbox string
                # Format: (\\All \\HasNoChildren) "/" "JobSearch2026"
                parts = mailbox_str.split('"')
                if len(parts) >= 2:
                    label_name = parts[-2]
                    break

        if not label_name:
            logger.warning(f"Label '{LINKEDIN_LABEL}' not found. Available labels:")
            for mailbox in mailboxes:
                logger.info(f"  {mailbox}")
            mail.close()
            mail.logout()
            return []

        # Step 3: Select the label
        status, _ = mail.select(label_name)
        if status != 'OK':
            logger.error(f"Could not select label '{label_name}'")
            mail.close()
            mail.logout()
            return []

        # Step 4: Search for unseen messages from any known LinkedIn sender address
        senders = LINKEDIN_EMAIL_FROM if isinstance(LINKEDIN_EMAIL_FROM, list) else [LINKEDIN_EMAIL_FROM]
        all_nums: set[bytes] = set()
        for sender in senders:
            status, result = mail.search(None, 'UNSEEN', 'FROM', sender)
            if status == 'OK' and result[0]:
                all_nums.update(result[0].split())

        if not all_nums:
            logger.info("No LinkedIn job alert emails found")
            mail.close()
            mail.logout()
            return []

        message_nums = [b' '.join(sorted(all_nums))]
        logger.info(f"Found {len(all_nums)} email(s) to parse")

        # Step 5: Parse each email and extract job listings
        for num in message_nums[0].split():
            status, msg_data = mail.fetch(num, '(RFC822)')
            if status != 'OK':
                continue

            msg = email.message_from_bytes(msg_data[0][1])

            # Extract job listings from email HTML
            job_listings = _parse_email_for_jobs(msg)
            jobs.extend(job_listings)

            # Mark as seen so we don't reprocess it
            mail.store(num, '+FLAGS', '\\Seen')

        mail.close()
        mail.logout()

        # Deduplicate within run, then drop URLs already in the Google Sheet
        sheet_seen = seen_urls or set()
        seen_in_run: set[str] = set()
        delta_jobs = []
        for job in jobs:
            if job["url"] not in seen_in_run and job["url"] not in sheet_seen:
                seen_in_run.add(job["url"])
                delta_jobs.append(job)

        # Step 6: Title filter on the email card, before spending a description request
        debug_blocked: list[tuple[str, str]] = []
        to_fetch = []
        for job in delta_jobs:
            reason = explain_filter_result(job["title"], allowlist, blocklist)
            if reason:
                debug_blocked.append((job["title"], reason))
            else:
                to_fetch.append(job)

        # Step 7: Fetch descriptions only for the jobs that passed
        logger.info(f"{len(to_fetch)} new job(s) to fetch descriptions for")
        kept = []
        for i, job in enumerate(to_fetch, 1):
            if i > 1:
                time.sleep(_PACE_SECS)
            logger.info(f"Fetching description {i}/{len(to_fetch)}: {job['title']}")
            page_data = _fetch_job_description(job["url"])
            job["content"] = page_data["content"]
            # The posting itself is authoritative; the email card is the fallback
            for key in ("title", "company", "location"):
                if page_data.get(key):
                    job[key] = page_data[key]
            # The posting's title can differ from the card's, so it is checked again
            reason = explain_filter_result(job["title"], allowlist, blocklist)
            if reason:
                debug_blocked.append((job["title"], reason))
            else:
                kept.append(job)

        log_filter_debug(logger, [j["title"] for j in delta_jobs], debug_blocked, [j["title"] for j in kept],
                         total=len(jobs), seen=len(jobs) - len(delta_jobs), new=len(kept))
        logger.info(f"Done — {len(kept)} new job(s) from LinkedIn alerts")
        return kept

    except Exception as e:
        logger.error(f"Error fetching jobs: {e}")
        return []


def _parse_email_for_jobs(msg: email.message.Message) -> list[dict]:
    """
    Parse a LinkedIn job alert email into one job stub per job card.

    The emails are table layouts in which each job has three links to /jobs/view/<id>:
    its logo (no text), its card, and its title alone. Only the card carries both
    lines needed here, the title and then "Company · Location (Workplace)":

        Lead / Staff Forward Deployed Engineer (SVP)
        Citi · London (Hybrid)

    Any other link to a job is ignored: "Apply now" buttons, and the "Jobs similar to
    <title> at <company>" header, which names the job the user viewed and has no card.

    Returns list of job stubs: {title, url, location, company, department, content}
    """
    # Get email body (HTML part)
    html_content = None
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == 'text/html':
                html_content = part.get_payload(decode=True).decode('utf-8', errors='ignore')
                break
    else:
        if msg.get_content_type() == 'text/html':
            html_content = msg.get_payload(decode=True).decode('utf-8', errors='ignore')

    if not html_content:
        return []

    soup = BeautifulSoup(html_content, 'html.parser')

    jobs: dict[str, dict] = {}
    has_job_links = False
    for link in soup.find_all('a', href=True):
        href = link['href']
        # Direct and tracking-redirect variants (linkedin.com/comm/jobs/view/JOBID) both
        # carry the job ID; rebuild the public URL, since /comm/ redirects need a login.
        job_id_match = re.search(r'/jobs/view/(\d+)', href)
        if 'linkedin.com' not in href or not job_id_match:
            continue
        has_job_links = True
        job_url = f"https://www.linkedin.com/jobs/view/{job_id_match.group(1)}/"
        if job_url in jobs:
            continue

        lines = link.get_text(separator='\n', strip=True).splitlines()
        if len(lines) < 2 or _CARD_SEPARATOR not in lines[1]:
            continue  # not a card: logo, title-only link, header or button

        title = lines[0]
        for suffix in LINKEDIN_TITLE_SUFFIXES:
            title = title.replace(suffix, '').strip()
        company, _, location = lines[1].partition(_CARD_SEPARATOR)
        jobs[job_url] = {
            "title": title,
            "url": job_url,
            "location": location.strip(),
            "company": company.strip(),
            "department": "",
            "content": "",  # filled from the posting in fetch_jobs
        }

    if has_job_links and not jobs:
        subject = str(make_header(decode_header(msg.get("Subject", ""))))
        logger.warning(f"LinkedIn email '{subject}' links to jobs but has no job cards — "
                       f"its layout may have changed; no jobs taken from it")

    return list(jobs.values())


def _fetch_job_description(job_url: str) -> dict:
    """
    Fetch full job description, title, company, and location from LinkedIn's guest job API.
    Throttled requests (see _RETRY_STATUSES) and network errors are retried with
    backoff. Every failure is logged at WARNING so it reaches the digest.
    Returns dict with content, title, company, location keys (empty strings on failure).
    """
    empty = {"content": "", "title": "", "company": "", "location": ""}

    job_id_match = re.search(r'/jobs/view/(\d+)', job_url)
    if not job_id_match:
        logger.warning(f"No job ID in LinkedIn URL, cannot fetch description: {job_url}")
        return empty
    api_url = _GUEST_JOB_API.format(job_id=job_id_match.group(1))

    last_error = ""
    for delay in (0, *_RETRY_DELAYS_SECS):
        if delay:
            time.sleep(delay)
        try:
            resp = requests.get(api_url, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECS)
        except requests.RequestException as e:
            last_error = f"{type(e).__name__}: {e}"
            continue
        if resp.status_code in _RETRY_STATUSES:
            last_error = f"HTTP {resp.status_code}"
            continue
        if resp.status_code != 200:
            logger.warning(f"Could not fetch description for {job_url}: HTTP {resp.status_code}")
            return empty
        return _parse_job_posting(resp.text, job_url)

    attempts = 1 + len(_RETRY_DELAYS_SECS)
    logger.warning(f"Could not fetch description for {job_url} after {attempts} attempts: {last_error}")
    return empty


def _parse_job_posting(html: str, job_url: str) -> dict:
    """Extract description, title, company, and location from a guest job API response."""
    soup = BeautifulSoup(html, 'html.parser')

    desc_el = soup.select_one('.show-more-less-html__markup')
    title_el = soup.select_one('.topcard__title')
    org_el = soup.select_one('a.topcard__org-name-link')
    # Two spans carry --bullet: the location and the applicant count
    loc_el = soup.select_one('.topcard__flavor--bullet:not(.num-applicants__figure)')

    content = ' '.join(desc_el.get_text(' ', strip=True).split())[:JOB_CONTENT_MAX_CHARS] if desc_el else ""
    if not content:
        logger.warning(f"No description found in LinkedIn response for {job_url}")

    return {
        "content": content,
        "title": title_el.get_text(strip=True) if title_el else "",
        "company": org_el.get_text(strip=True) if org_el else "",
        "location": loc_el.get_text(strip=True) if loc_el else "",
    }

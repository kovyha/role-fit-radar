import json
from unittest.mock import patch, MagicMock, AsyncMock

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from sources.citadel import _job_posting, _parse_detail, fetch_jobs
from bs4 import BeautifulSoup

BASE = "https://www.citadel.com"


def _listing(cards, total=None):
    """One listing page: a featured carousel (same card markup, must be ignored), the count label and the cards."""
    items = "".join(
        f'<li><a href="/careers/details/{slug}/" data-career-card="true"><div data-career-card-content="true">'
        f'<h3><span>{title}</span></h3><p>{locations}</p></div><div data-career-card-cta="true">Apply Now</div></a></li>'
        for slug, title, locations in cards
    )
    carousel = '<div><a href="/careers/details/featured-role/" data-career-card="true"><h3>Featured Role</h3><p>London</p></a></div>'
    count = f'<p data-careers-listing-count="true">Viewing 10 of {total}</p>' if total is not None else ""
    return f"<html><body>{carousel}<div data-careers-listing-column-body>{count}<ul data-careers-listing-list>{items}</ul></div></body></html>"


def _detail(body="<h1>Python Quantitative Developer</h1><p>London, New York</p><p>Build research tools.</p>", posted="2026-12-01"):
    org = json.dumps({"@context": "https://schema.org", "@type": "Organization", "name": "Citadel"})
    posting = json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "title": "x",
                          "description": "Plain JSON-LD description.", "datePosted": posted})
    main = f'<main data-career-details="true">{body}</main>' if body is not None else ""
    return (f'<html><head><title>Python Quantitative Developer - Citadel</title>'
            f'<script type="application/ld+json">{org}</script><script type="application/ld+json">{posting}</script>'
            f"</head><body>{main}</body></html>")


QUANT_DEV = ("python-quantitative-developer", "Python Quantitative Developer", "London, New York")
EXEC_TRADER = ("client-execution-trading", "Client Execution Trading", "London")
NY_ONLY = ("equities-trader", "Equities Trader", "New York")
INTERN = ("investment-trading-intern-europe", "Investment & Trading Intern (Europe)", "London")
HR = ("hr-business-partner-emea", "HR Business Partner (EMEA)", "London")


CHALLENGE = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"


class _FakeResponse:
    def __init__(self, status):
        self.status = status


class _FakePage:
    """A browser tab: on the listing, Next clicks advance through `listing`; goto() a role URL
    shows `details[url]`, a (status, html) pair — or (status, challenge_html, html_once_cleared)."""

    def __init__(self, listing, details=None, *, goto_error=None, stuck_clicks=0, listing_blocked=False):
        self.listing = listing
        self.idx = 0
        self.details = details or {}
        self.goto_error = goto_error
        self.listing_blocked = listing_blocked
        self.stuck_clicks = stuck_clicks
        self.last_click_advanced = True
        self.clicks = 0
        self.shown = None  # the role page in the tab; None while on the listing
        self.fetched = []
        self.user_agents = []  # one per browser.new_page() — each a fresh session
        self.closed = 0

    async def goto(self, url, **kwargs):
        if url.endswith("/careers/open-opportunities/"):
            if self.goto_error:
                raise self.goto_error
            return _FakeResponse(403 if self.listing_blocked else 200)
        self.fetched.append(url)
        detail = self.details.get(url, (200, _detail()))
        if isinstance(detail, Exception):
            raise detail
        self.shown = detail
        return _FakeResponse(detail[0])

    async def title(self):
        html = self.shown[1] if self.shown else (CHALLENGE if self.listing_blocked else self.listing[self.idx])
        heading = BeautifulSoup(html, "html.parser").title
        return heading.get_text() if heading else ""

    async def wait_for_selector(self, selector, **kwargs):
        if self.shown is None:
            if self.listing_blocked:
                raise PlaywrightTimeoutError("Timeout 30000ms exceeded")
            return
        if len(self.shown) < 3:
            raise PlaywrightTimeoutError("Timeout 30000ms exceeded")
        self.shown = (200, self.shown[2])

    async def wait_for_timeout(self, ms):
        pass

    async def content(self):
        return self.shown[1] if self.shown else self.listing[self.idx]

    def locator(self, selector):
        return _FakeNextButton(self)

    async def wait_for_function(self, expression, arg=None, timeout=None):
        if not self.last_click_advanced:
            raise TimeoutError("Timeout 10000ms exceeded")

    async def evaluate(self, expression, arg=None):
        assert expression == "navigator.userAgent"
        return "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/145.0.7632.6 Safari/537.36"

    async def close(self):
        self.closed += 1


class _FakeNextButton:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def is_enabled(self):
        return self.page.idx < len(self.page.listing) - 1

    async def click(self):
        self.page.clicks += 1
        if self.page.stuck_clicks:
            self.page.stuck_clicks -= 1
            self.page.last_click_advanced = False
        else:
            self.page.idx += 1
            self.page.last_click_advanced = True


def _playwright(page):
    browser = MagicMock()

    async def new_page(**kwargs):
        page.user_agents.append(kwargs.get("user_agent"))
        return page

    browser.new_page = AsyncMock(side_effect=new_page)
    browser.close = AsyncMock()
    p = MagicMock()
    p.chromium.launch = AsyncMock(return_value=browser)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=p)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm), browser


def _fetch(page, **kwargs):
    factory, browser = _playwright(page)
    with patch("sources.citadel.async_playwright", factory), patch("sources.citadel._DETAIL_PACING_SECS", 0):
        jobs = fetch_jobs("www.citadel.com", "London", **kwargs)
    return jobs, browser


def _url(card):
    return f"{BASE}/careers/details/{card[0]}/"


class TestFetchJobs:
    def test_location_match(self):
        jobs, _ = _fetch(_FakePage([_listing([QUANT_DEV, NY_ONLY])]), allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Python Quantitative Developer"]

    def test_featured_carousel_cards_ignored(self):
        page = _FakePage([_listing([QUANT_DEV])])

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert [j["url"] for j in jobs] == [_url(QUANT_DEV)]

    def test_title_filter_pass(self):
        jobs, _ = _fetch(_FakePage([_listing([QUANT_DEV])]), allowlist=frozenset({"quant"}), blocklist=frozenset())

        assert len(jobs) == 1

    def test_title_filter_reject_irrelevant(self):
        page = _FakePage([_listing([HR])])

        jobs, _ = _fetch(page, allowlist=frozenset({"quant"}), blocklist=frozenset())

        assert jobs == []
        assert page.fetched == []

    def test_title_filter_reject_blocklist(self):
        page = _FakePage([_listing([QUANT_DEV, INTERN])])

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset({"intern"}))

        assert [j["title"] for j in jobs] == ["Python Quantitative Developer"]
        assert page.fetched == [_url(QUANT_DEV)]

    def test_seen_url_skipped_without_description_fetch(self):
        page = _FakePage([_listing([QUANT_DEV, EXEC_TRADER])])

        jobs, _ = _fetch(page, seen_urls={_url(QUANT_DEV)}, allowlist=frozenset(), blocklist=frozenset())

        assert [j["url"] for j in jobs] == [_url(EXEC_TRADER)]
        assert page.fetched == [_url(EXEC_TRADER)]

    def test_listing_load_failure_returns_empty_and_logs_error(self, caplog):
        page = _FakePage([_listing([QUANT_DEV])], goto_error=TimeoutError("Timeout 30000ms exceeded"))

        jobs, browser = _fetch(page)

        assert jobs == []
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        assert "did not load" in errors[0] and "(TimeoutError; no response, page title" in errors[0]
        browser.close.assert_awaited_once()

    def test_listing_stuck_on_challenge_reports_status_and_title(self, caplog):
        jobs, _ = _fetch(_FakePage([_listing([QUANT_DEV])], listing_blocked=True))

        assert jobs == []
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        assert "(TimeoutError; HTTP 403, page title 'Just a moment...')" in errors[0]

    def test_required_fields(self):
        jobs, _ = _fetch(_FakePage([_listing([QUANT_DEV])]), allowlist=frozenset(), blocklist=frozenset())

        job = jobs[0]
        assert set(job) == {"title", "url", "location", "department", "content", "first_published"}
        assert job["url"] == _url(QUANT_DEV)
        assert job["location"] == "London, New York"
        assert job["content"] == "Python Quantitative Developer\nLondon, New York\nBuild research tools."
        assert job["first_published"] == "2026-12-01"

    def test_browser_user_agent_sent_without_headless(self):
        page = _FakePage([_listing([QUANT_DEV])])

        _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        sent = [ua for ua in page.user_agents if ua]
        assert sent and set(sent) == {"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.7632.6 Safari/537.36"}

    def test_each_role_page_loaded_in_its_own_session(self):
        page = _FakePage([_listing([QUANT_DEV, EXEC_TRADER])], details={_url(EXEC_TRADER): RuntimeError("net::ERR_ABORTED")})

        _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        # user-agent probe + listing + one per role; the probe and every role session are closed
        assert len(page.user_agents) == 4
        assert page.closed == 3

    def test_clicks_through_every_page(self):
        page = _FakePage([_listing([QUANT_DEV, HR], total=3), _listing([EXEC_TRADER], total=3)])

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Python Quantitative Developer", "HR Business Partner (EMEA)", "Client Execution Trading"]
        assert page.clicks == 1

    def test_click_that_does_not_take_is_retried(self, caplog):
        page = _FakePage([_listing([QUANT_DEV], total=2), _listing([EXEC_TRADER], total=2)], stuck_clicks=1)

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 2
        assert page.clicks == 2
        assert not [r for r in caplog.records if r.levelno >= 30]

    def test_stuck_listing_warns_and_keeps_first_page(self, caplog):
        page = _FakePage([_listing([QUANT_DEV], total=79), _listing([EXEC_TRADER], total=79)], stuck_clicks=99)

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Python Quantitative Developer"]
        messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any("did not move past page 1" in m for m in messages)
        assert any("Collected 1 of the 79 listed roles" in m for m in messages)

    def test_page_cap_logs_warning(self, caplog):
        page = _FakePage([_listing([(f"role-{i}", f"Quant Developer {i}", "London")]) for i in range(5)])

        with patch("sources.citadel._MAX_PAGES", 2):
            _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert any(r.levelname == "WARNING" and "Stopped after 2 pages" in r.getMessage() for r in caplog.records)

    def test_refusal_stops_description_fetches_and_reports_once(self, caplog):
        page = _FakePage([_listing([QUANT_DEV, EXEC_TRADER, HR])], details={_url(EXEC_TRADER): (403, "Forbidden")})

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Python Quantitative Developer", "Client Execution Trading", "HR Business Partner (EMEA)"]
        assert [bool(j["content"]) for j in jobs] == [True, False, False]
        assert jobs[2]["first_published"] is None
        assert page.fetched == [_url(QUANT_DEV), _url(EXEC_TRADER)]  # nothing asked after the refusal
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert errors == ["Role pages refused (HTTP 403) — 2 role(s) listed without a description; open them in a browser"]

    def test_challenge_that_does_not_clear_counts_as_refusal(self, caplog):
        page = _FakePage([_listing([QUANT_DEV, EXEC_TRADER])], details={_url(QUANT_DEV): (403, CHALLENGE)})

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert [j["content"] for j in jobs] == ["", ""]
        assert page.fetched == [_url(QUANT_DEV)]
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert errors == ["Role pages refused (Cloudflare challenge) — 2 role(s) listed without a description; open them in a browser"]

    def test_challenge_that_clears_gives_the_role_page(self, caplog):
        page = _FakePage([_listing([QUANT_DEV])], details={_url(QUANT_DEV): (403, CHALLENGE, _detail())})

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == "Python Quantitative Developer\nLondon, New York\nBuild research tools."
        assert jobs[0]["first_published"] == "2026-12-01"
        assert not [r for r in caplog.records if r.levelno >= 30]

    def test_detail_fetch_exception_logged_as_error(self, caplog):
        page = _FakePage([_listing([QUANT_DEV])], details={_url(QUANT_DEV): RuntimeError("Execution context was destroyed")})

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "ERROR" and "Execution context" in r.getMessage() for r in caplog.records)

    def test_detail_without_description_logs_warning(self, caplog):
        bare = "<html><head><title>Python Quantitative Developer - Citadel</title></head><body></body></html>"
        page = _FakePage([_listing([QUANT_DEV])], details={_url(QUANT_DEV): (200, bare)})

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "WARNING" and "No description" in r.getMessage() for r in caplog.records)

    def test_card_without_title_skipped_with_warning(self, caplog):
        broken = _listing([QUANT_DEV]).replace("<h3><span>Python Quantitative Developer</span></h3>", "")
        page = _FakePage([broken.replace("<ul data-careers-listing-list>", '<ul data-careers-listing-list><li><a href="/careers/details/x/" data-career-card="true"></a></li>')])

        jobs, _ = _fetch(page, allowlist=frozenset(), blocklist=frozenset())

        assert jobs == []
        assert any(r.levelname == "WARNING" and "no title or link" in r.getMessage() for r in caplog.records)


class TestParseDetail:
    def test_main_text_preferred_and_truncated(self):
        content, posted = _parse_detail(_detail(body="<p>" + "x" * 7000 + "</p>"))

        assert content == "x" * 6000
        assert posted == "2026-12-01"

    def test_falls_back_to_json_ld_description(self):
        content, posted = _parse_detail(_detail(body=None))

        assert content == "Plain JSON-LD description."
        assert posted == "2026-12-01"

    def test_no_date_posted(self):
        assert _parse_detail(_detail(posted=None))[1] is None


class TestJobPosting:
    def _soup(self, *blocks):
        return BeautifulSoup("".join(f'<script type="application/ld+json">{b}</script>' for b in blocks), "html.parser")

    def test_list_and_graph_forms(self):
        posting = {"@type": "JobPosting", "title": "t"}
        assert _job_posting(self._soup(json.dumps([{"@type": "WebPage"}, posting]))) == posting
        assert _job_posting(self._soup(json.dumps({"@graph": [{"@type": "WebPage"}, posting]}))) == posting

    def test_invalid_json_skipped(self):
        posting = {"@type": "JobPosting", "title": "t"}
        assert _job_posting(self._soup("{not json", json.dumps(posting))) == posting

    def test_none_found(self):
        assert _job_posting(self._soup(json.dumps({"@type": "Organization"}), json.dumps("a string"))) == {}


class TestMainDispatch:
    def test_config_entry_routes_to_source(self):
        from main import _fetch_with_company_context
        company = {"name": "Citadel Securities", "source": "citadel", "domain": "www.citadelsecurities.com"}
        job = {"title": "t", "url": "u", "location": "London", "department": "", "content": "c"}

        with patch("main.citadel_fetch", return_value=[job]) as mock_fetch:
            jobs = _fetch_with_company_context(company, set(), frozenset({"trading"}), frozenset({"intern"}))

        assert jobs == [job]
        assert mock_fetch.call_args.args[0] == "www.citadelsecurities.com"
        assert mock_fetch.call_args.kwargs["blocklist"] == frozenset({"intern"})

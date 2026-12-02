import logging

import pytest
import requests
from unittest.mock import MagicMock, call, patch

from sources.gmail_linkedin import _parse_email_for_jobs


class TestParseEmailForJobs:
    """Tests for _parse_email_for_jobs() — pure parsing without mocking."""

    def test_parse_email_finds_jobs(self, create_email_message, linkedin_email_html):
        """LinkedIn job URLs are extracted from email HTML."""
        msg = create_email_message(linkedin_email_html)

        jobs = _parse_email_for_jobs(msg)

        assert len(jobs) == 3
        urls = [j['url'] for j in jobs]
        assert "https://www.linkedin.com/jobs/view/123456/" in urls
        assert "https://www.linkedin.com/jobs/view/789012/" in urls
        assert "https://www.linkedin.com/jobs/view/345678/" in urls

    def test_parse_email_strips_query_params(self, create_email_message, linkedin_email_html):
        """Query parameters are stripped from job URLs."""
        msg = create_email_message(linkedin_email_html)

        jobs = _parse_email_for_jobs(msg)

        # URLs should not contain trackingId parameter
        for job in jobs:
            assert "trackingId" not in job['url']
            assert "?" not in job['url']

    def test_parse_email_no_linkedin_links(self, create_email_message, linkedin_email_no_jobs_html):
        """Email without LinkedIn job links returns empty list."""
        msg = create_email_message(linkedin_email_no_jobs_html)

        jobs = _parse_email_for_jobs(msg)

        assert jobs == []

    def test_parse_email_multipart(self, create_email_message, linkedin_email_html):
        """Multipart email with text and HTML picks the HTML part."""
        msg = create_email_message(linkedin_email_html, is_multipart=True)

        jobs = _parse_email_for_jobs(msg)

        # Should extract jobs from HTML, not fail on multipart
        assert len(jobs) == 3

    def test_parse_email_reads_each_jobs_own_card(self, create_email_message, linkedin_email_html):
        """Title, company and location come from each job's own card, not from shared email text."""
        msg = create_email_message(linkedin_email_html)

        jobs = {j["url"].split("/")[-2]: j for j in _parse_email_for_jobs(msg)}

        assert {k: (j["title"], j["company"], j["location"]) for k, j in jobs.items()} == {
            "123456": ("Senior Software Engineer", "Google", "London, UK"),
            "789012": ("Product Manager", "Microsoft", "London, UK (Hybrid)"),
            "345678": ("Data Scientist", "Meta", "San Francisco, CA"),
        }

    def test_parse_email_ignores_similar_jobs_header(self, create_email_message, linkedin_email_html):
        """The 'Jobs similar to <title> at <company>' header is not a job card."""
        msg = create_email_message(linkedin_email_html)

        jobs = _parse_email_for_jobs(msg)

        assert all("999999" not in j["url"] for j in jobs)
        assert all(j["title"] != "Jobs similar to" for j in jobs)

    def test_parse_email_ignores_button_before_card(self, create_email_message, linkedin_email_html):
        """An 'Apply now' link that precedes a job's card does not become its title."""
        msg = create_email_message(linkedin_email_html)

        jobs = _parse_email_for_jobs(msg)

        assert "Apply now" not in [j["title"] for j in jobs]
        assert len(jobs) == 3  # one stub per job, however many links point at it

    def test_parse_email_requires_linkedin_url(self, create_email_message):
        """A card only counts when its link is a linkedin.com /jobs/view/<id> URL."""
        card = '<a href="{}"><span>Quant Dev</span><p>Acme · London</p></a>'
        html = "<html><body>" + "".join(card.format(u) for u in (
            "https://www.linkedin.com/jobs/view/123/",
            "https://www.linkedin.com/feed/",
            "https://www.example.com/jobs/view/456/",
        )) + "</body></html>"
        msg = create_email_message(html)

        jobs = _parse_email_for_jobs(msg)

        assert [j["url"] for j in jobs] == ["https://www.linkedin.com/jobs/view/123/"]

    def test_parse_email_warns_when_job_links_have_no_cards(self, create_email_message, caplog):
        """Job links without any card mean the layout changed: logged at WARNING, no jobs taken."""
        html = """<html><body>
            <a href="https://www.linkedin.com/jobs/view/123/">Quant Dev at Acme in London</a>
        </body></html>"""
        msg = create_email_message(html)

        with caplog.at_level(logging.WARNING):
            jobs = _parse_email_for_jobs(msg)

        assert jobs == []
        assert any(r.levelno == logging.WARNING and "no job cards" in r.getMessage() for r in caplog.records)


FAKE_ENV = {"GMAIL_USER": "test@example.com", "GMAIL_APP_PASSWORD": "testpassword"}


class TestFetchJobsIMAP:
    """Tests for fetch_jobs() IMAP flow with mocking."""

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    @patch('sources.gmail_linkedin._fetch_job_description')
    def test_fetch_jobs_label_found(self, mock_fetch_desc, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message):
        """Jobs are returned when label is found."""
        mock_imap = mock_imap_connection
        mock_imap_class.return_value = mock_imap

        test_msg = create_email_message(linkedin_email_html)
        msg_bytes = test_msg.as_bytes()
        mock_imap.fetch.return_value = ('OK', [(None, msg_bytes)])
        mock_fetch_desc.return_value = {"content": "Job description content", "company": "", "location": ""}

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert len(jobs) > 0
        assert mock_imap.store.called

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_label_missing(self, mock_imap_class, mock_imap_connection):
        """Missing label returns empty list."""
        mock_imap = mock_imap_connection
        mock_imap.list.return_value = (
            'OK',
            [
                b'(\\All \\HasNoChildren) "/" "INBOX"',
                b'(\\HasNoChildren) "/" "[Gmail]/All Mail"'
            ]
        )
        mock_imap_class.return_value = mock_imap

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert jobs == []
        assert mock_imap.close.called
        assert mock_imap.logout.called

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_no_messages(self, mock_imap_class, mock_imap_connection):
        """Empty search result returns empty list."""
        mock_imap = mock_imap_connection
        mock_imap.search.return_value = ('OK', [b''])
        mock_imap_class.return_value = mock_imap

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert jobs == []

    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_imap_error(self, mock_imap_class):
        """IMAP connection error returns empty list."""
        mock_imap_class.side_effect = Exception("IMAP connection failed")

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert jobs == []

    def test_fetch_jobs_missing_credentials(self):
        """Missing credentials returns empty list before connecting."""
        with patch.dict('os.environ', {}, clear=True):
            from sources.gmail_linkedin import fetch_jobs
            jobs = fetch_jobs()
            assert jobs == []

    @patch.dict('os.environ', {"GMAIL_USER": "test@example.com", "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop"})
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_strips_spaces_from_app_password(self, mock_imap_class, mock_imap_connection):
        """App password spaces are stripped before IMAP login (Google formats them as 'xxxx xxxx xxxx xxxx')."""
        mock_imap = mock_imap_connection
        mock_imap_class.return_value = mock_imap
        mock_imap.search.return_value = ('OK', [b''])

        from sources.gmail_linkedin import fetch_jobs
        fetch_jobs()

        args, _ = mock_imap.login.call_args
        assert args[1] == "abcdefghijklmnop"

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_list_not_ok(self, mock_imap_class, mock_imap_connection):
        """mail.list() non-OK status closes connection and returns empty list."""
        mock_imap = mock_imap_connection
        mock_imap.list.return_value = ('FAIL', [])
        mock_imap_class.return_value = mock_imap

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert jobs == []
        assert mock_imap.close.called
        assert mock_imap.logout.called

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_fetch_jobs_select_not_ok(self, mock_imap_class, mock_imap_connection):
        """mail.select() non-OK status closes connection and returns empty list."""
        mock_imap = mock_imap_connection
        mock_imap.select.return_value = ('FAIL', [])
        mock_imap_class.return_value = mock_imap

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs()

        assert jobs == []
        assert mock_imap.close.called
        assert mock_imap.logout.called

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    @patch('sources.gmail_linkedin._fetch_job_description')
    def test_fetch_jobs_prefers_posting_over_email_card(self, mock_fetch_desc, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message):
        """Non-empty title/company/location from the posting overwrite the email card's values."""
        mock_imap = mock_imap_connection
        mock_imap_class.return_value = mock_imap
        test_msg = create_email_message(linkedin_email_html)
        mock_imap.fetch.return_value = ('OK', [(None, test_msg.as_bytes())])
        mock_fetch_desc.return_value = {
            "content": "Full job description",
            "title": "Research Engineer",
            "company": "DeepMind",
            "location": "Zurich",
        }

        from sources.gmail_linkedin import fetch_jobs
        jobs = fetch_jobs(blocklist=frozenset())  # no title filter: this test is about the overwrite

        assert len(jobs) == 3
        assert all((j["title"], j["company"], j["location"]) == ("Research Engineer", "DeepMind", "Zurich")
                   for j in jobs)

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    @patch('sources.gmail_linkedin._fetch_job_description')
    def test_fetch_jobs_keeps_email_card_when_fetch_fails(self, mock_fetch_desc, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message):
        """With nothing from the posting, the email card's title/company/location are kept."""
        mock_imap = mock_imap_connection
        mock_imap_class.return_value = mock_imap
        mock_imap.fetch.return_value = ('OK', [(None, create_email_message(linkedin_email_html).as_bytes())])
        mock_fetch_desc.return_value = {"content": "", "title": "", "company": "", "location": ""}

        from sources.gmail_linkedin import fetch_jobs
        jobs = {j["url"].split("/")[-2]: j for j in fetch_jobs()}

        assert (jobs["123456"]["title"], jobs["123456"]["company"], jobs["123456"]["location"]) == (
            "Senior Software Engineer", "Google", "London, UK")
        assert jobs["123456"]["content"] == ""

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    @patch('sources.gmail_linkedin._fetch_job_description')
    def test_fetch_jobs_paces_description_requests(self, mock_fetch_desc, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message, no_sleep):
        """Description requests are spaced _PACE_SECS apart (none before the first)."""
        mock_imap = mock_imap_connection
        mock_imap_class.return_value = mock_imap
        mock_imap.fetch.return_value = ('OK', [(None, create_email_message(linkedin_email_html).as_bytes())])
        mock_fetch_desc.return_value = {"content": "JD", "company": "", "location": ""}

        from sources.gmail_linkedin import fetch_jobs, _PACE_SECS
        jobs = fetch_jobs()

        assert len(jobs) > 1
        assert no_sleep.call_args_list == [call(_PACE_SECS)] * (len(jobs) - 1)


class TestFetchJobsTitleFilter:
    """The email fixture holds three cards: Senior Software Engineer (123456), Product Manager
    (789012) and Data Scientist (345678)."""

    def _run(self, mock_imap_class, mock_imap_connection, email_bytes, desc, **filters):
        mock_imap_class.return_value = mock_imap_connection
        mock_imap_connection.fetch.return_value = ('OK', [(None, email_bytes)])
        with patch('sources.gmail_linkedin._fetch_job_description', side_effect=desc) as mock_fetch:
            from sources.gmail_linkedin import fetch_jobs
            jobs = fetch_jobs(**filters)
        return jobs, [c.args[0].split("/")[-2] for c in mock_fetch.call_args_list]

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_blocklisted_card_is_dropped_before_its_description_is_fetched(
            self, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message, no_sleep):
        jobs, fetched = self._run(mock_imap_class, mock_imap_connection,
                                  create_email_message(linkedin_email_html).as_bytes(),
                                  lambda url: {"content": "JD"}, blocklist=frozenset({"product manager"}))

        assert [j["title"] for j in jobs] == ["Senior Software Engineer", "Data Scientist"]
        assert "789012" not in fetched, "no description request for a blocked title"

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_posting_title_is_checked_again_after_the_fetch(
            self, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message, no_sleep):
        # The card says "Data Scientist", but the posting's own title is an AVP role
        def desc(url):
            title = "Data Scientist - Assistant Vice President" if "345678" in url else ""
            return {"content": "JD", "title": title}

        jobs, fetched = self._run(mock_imap_class, mock_imap_connection,
                                  create_email_message(linkedin_email_html).as_bytes(),
                                  desc, blocklist=frozenset({"assistant vice president"}))

        assert "345678" in fetched
        assert [j["title"] for j in jobs] == ["Senior Software Engineer", "Product Manager"]

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_default_is_blocklist_only(
            self, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message, no_sleep):
        # None of these titles contains a TITLE_TERMS allowlist term, yet with no lists passed
        # the source applies TITLE_BLOCKLIST only, so just the blocklisted title is dropped.
        with patch('sources.gmail_linkedin.TITLE_BLOCKLIST', frozenset({"product manager"})):
            jobs, _ = self._run(mock_imap_class, mock_imap_connection,
                                create_email_message(linkedin_email_html).as_bytes(),
                                lambda url: {"content": "JD"})

        assert [j["title"] for j in jobs] == ["Senior Software Engineer", "Data Scientist"]

    @patch.dict('os.environ', FAKE_ENV)
    @patch('sources.gmail_linkedin.imaplib.IMAP4_SSL')
    def test_blocked_titles_are_logged_in_the_filter_summary(
            self, mock_imap_class, mock_imap_connection, linkedin_email_html, create_email_message, no_sleep, caplog):
        with caplog.at_level(logging.INFO):
            self._run(mock_imap_class, mock_imap_connection, create_email_message(linkedin_email_html).as_bytes(),
                      lambda url: {"content": "JD"}, blocklist=frozenset({"product manager"}))

        assert any("1 blocked" in r.getMessage() for r in caplog.records)


class TestMainDispatch:
    def test_config_lists_are_passed_to_the_linkedin_source(self):
        from main import _fetch_with_company_context
        company = {"name": "LinkedIn", "source": "linkedin_email"}

        with patch("main.linkedin_fetch", return_value=[]) as mock_fetch:
            _fetch_with_company_context(company, {"u"}, frozenset(), frozenset({"avp"}))

        assert mock_fetch.call_args.kwargs == {"seen_urls": {"u"}, "allowlist": frozenset(), "blocklist": frozenset({"avp"})}


# Trimmed from a real guest API response. The applicant-count element also carries
# --bullet; it is placed before the location here so the test proves it is excluded.
GUEST_JOB_HTML = """
<section class="top-card-layout">
  <h2 class="top-card-layout__title topcard__title">Senior Lead Software Engineer</h2>
  <a class="topcard__org-name-link topcard__flavor--black-link" href="https://uk.linkedin.com/company/x">
    Archer
  </a>
  <figure class="num-applicants__figure topcard__flavor--metadata topcard__flavor--bullet">
    <figcaption class="num-applicants__caption">Over 200 applicants</figcaption>
  </figure>
  <span class="topcard__flavor topcard__flavor--bullet">
    London, England, United Kingdom
  </span>
</section>
<div class="show-more-less-html__markup">
  <p>Build   market risk</p><ul><li>systems.</li></ul>
</div>
"""


def _resp(status: int, text: str = "") -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.text = text
    return r


@pytest.fixture(autouse=True)
def no_sleep():
    """Skip real pacing/backoff sleeps in every test; request by name to assert on them."""
    with patch("sources.gmail_linkedin.time.sleep") as mock_sleep:
        yield mock_sleep


class TestFetchJobDescription:
    """Tests for _fetch_job_description() — LinkedIn guest job API with retry."""

    URL = "https://www.linkedin.com/jobs/view/4495699718/"

    def test_returns_content_company_location(self, no_sleep):
        """Happy path: description, company, and location are parsed from the guest API."""
        with patch("sources.gmail_linkedin.requests.get", return_value=_resp(200, GUEST_JOB_HTML)) as mock_get:
            from sources.gmail_linkedin import _fetch_job_description
            result = _fetch_job_description(self.URL)

        assert mock_get.call_args.args[0] == "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4495699718"
        assert result == {
            "content": "Build market risk systems.",
            "title": "Senior Lead Software Engineer",
            "company": "Archer",
            "location": "London, England, United Kingdom",
        }
        no_sleep.assert_not_called()

    def test_retries_throttled_request_then_succeeds(self, no_sleep):
        """429 and 999 are retried with backoff until a 200 arrives."""
        responses = [_resp(429), _resp(999), _resp(200, GUEST_JOB_HTML)]
        with patch("sources.gmail_linkedin.requests.get", side_effect=responses) as mock_get:
            from sources.gmail_linkedin import _fetch_job_description, _RETRY_DELAYS_SECS
            result = _fetch_job_description(self.URL)

        assert result["content"] == "Build market risk systems."
        assert mock_get.call_count == 3
        assert no_sleep.call_args_list == [call(d) for d in _RETRY_DELAYS_SECS[:2]]

    def test_retries_network_error_then_succeeds(self):
        """A timeout or connection error is retried like a throttled response."""
        responses = [requests.Timeout("read timed out"), _resp(200, GUEST_JOB_HTML)]
        with patch("sources.gmail_linkedin.requests.get", side_effect=responses):
            from sources.gmail_linkedin import _fetch_job_description
            result = _fetch_job_description(self.URL)

        assert result["company"] == "Archer"

    def test_gives_up_after_all_retries_and_warns(self, caplog):
        """Persistent throttling returns empty data and logs a WARNING naming the URL and status."""
        with patch("sources.gmail_linkedin.requests.get", return_value=_resp(429)) as mock_get:
            from sources.gmail_linkedin import _fetch_job_description, _RETRY_DELAYS_SECS
            with caplog.at_level(logging.WARNING):
                result = _fetch_job_description(self.URL)

        assert result == {"content": "", "title": "", "company": "", "location": ""}
        assert mock_get.call_count == 1 + len(_RETRY_DELAYS_SECS)
        assert any(r.levelno == logging.WARNING and self.URL in r.message and "HTTP 429" in r.message
                   for r in caplog.records)

    def test_non_retryable_status_warns_without_retry(self, no_sleep, caplog):
        """A 404 (posting removed) is not retried, and is logged at WARNING."""
        with patch("sources.gmail_linkedin.requests.get", return_value=_resp(404)) as mock_get:
            from sources.gmail_linkedin import _fetch_job_description
            with caplog.at_level(logging.WARNING):
                result = _fetch_job_description(self.URL)

        assert result["content"] == ""
        assert mock_get.call_count == 1
        no_sleep.assert_not_called()
        assert any(r.levelno == logging.WARNING and "HTTP 404" in r.message for r in caplog.records)

    def test_missing_description_warns(self, caplog):
        """A 200 response without the description element is logged at WARNING."""
        html = '<a class="topcard__org-name-link">Archer</a>'
        with patch("sources.gmail_linkedin.requests.get", return_value=_resp(200, html)):
            from sources.gmail_linkedin import _fetch_job_description
            with caplog.at_level(logging.WARNING):
                result = _fetch_job_description(self.URL)

        assert result == {"content": "", "title": "", "company": "Archer", "location": ""}
        assert any(r.levelno == logging.WARNING and "No description" in r.message for r in caplog.records)

    def test_url_without_job_id_warns_without_request(self, caplog):
        """A URL with no /jobs/view/<id> segment is logged and never requested."""
        with patch("sources.gmail_linkedin.requests.get") as mock_get:
            from sources.gmail_linkedin import _fetch_job_description
            with caplog.at_level(logging.WARNING):
                result = _fetch_job_description("https://www.linkedin.com/jobs/search/")

        assert result["content"] == ""
        mock_get.assert_not_called()
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_content_truncated_to_max_chars(self):
        """Description longer than JOB_CONTENT_MAX_CHARS is truncated."""
        html = f'<div class="show-more-less-html__markup">{"x" * 10000}</div>'
        with patch("sources.gmail_linkedin.requests.get", return_value=_resp(200, html)):
            from sources.gmail_linkedin import _fetch_job_description
            from config import JOB_CONTENT_MAX_CHARS
            result = _fetch_job_description(self.URL)

        assert len(result["content"]) == JOB_CONTENT_MAX_CHARS

import json
from unittest.mock import patch, MagicMock

import requests

from sources.google_careers import (
    GOOGLE_CAREERS_RESULTS_URL,
    _extract_results,
    _parse_entry,
    fetch_jobs,
)


def _entry(job_id, title, locations, *, quals="<p>PhD or equivalent.</p>",
           about="<p>About the team.</p>", resp="<ul><li>Build things.</li></ul>",
           created=1791887872):
    """A job record in Google Careers' positional layout (20 fields)."""
    e = [None] * 20
    e[0] = job_id
    e[1] = title
    e[2] = f"https://www.google.com/about/careers/applications/signin?jobId={job_id}"
    e[3] = [None, resp]
    e[4] = [None, quals]
    e[7] = "DeepMind"
    e[8] = "en-US"
    e[9] = [[loc, [loc], loc.split(",")[0], None, None, "XX"] for loc in locations]
    e[10] = [None, about]
    e[12] = [created, 0] if created is not None else None
    return e


def _page_html(entries, total, page_size=20):
    """Mimic the real page: a company-list data block first, then the results block."""
    companies = [[["projects/x/companies/1", "DeepMind", "deepmind"],
                  ["projects/x/companies/2", "Google", "google"]]]
    results = [entries, None, total, page_size]
    return (
        "<html><body><h3>Locations</h3>"
        f"<script nonce=\"n\">AF_initDataCallback({{key: 'ds:0', hash: '1', data:{json.dumps(companies)}, sideChannel: {{}}}});</script>"
        f"<script nonce=\"n\">AF_initDataCallback({{key: 'ds:1', hash: '2', data:{json.dumps(results)}, sideChannel: {{}}}});</script>"
        "</body></html>"
    )


def _resp(html):
    m = MagicMock()
    m.text = html
    m.url = GOOGLE_CAREERS_RESULTS_URL
    return m


LONDON_ENGINEER = _entry("111", "Research Engineer, Gemini, DeepMind", ["London, UK"])
MULTI_LOCATION = _entry("222", "Software Engineer, Robotics, DeepMind", ["Mountain View, CA, USA", "London, UK"])
US_ONLY = _entry("333", "Research Scientist, Robotics, DeepMind", ["Mountain View, CA, USA"])
PROGRAM_MANAGER = _entry("444", "Technical Program Manager, Gemma, DeepMind", ["London, UK"])
INTERN = _entry("555", "Student Researcher Intern, DeepMind", ["London, UK"])


def _fetch(entries, total=None, **kwargs):
    total = len(entries) if total is None else total
    with patch("requests.get", return_value=_resp(_page_html(entries, total))) as mock_get, \
         patch("sources.google_careers.time.sleep"):
        jobs = fetch_jobs("DeepMind", "London", **kwargs)
    return jobs, mock_get


class TestFetchJobs:
    def test_location_match(self):
        jobs, _ = _fetch([LONDON_ENGINEER, US_ONLY], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Research Engineer, Gemini, DeepMind"]

    def test_secondary_location_matches(self):
        jobs, _ = _fetch([MULTI_LOCATION], allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 1
        assert jobs[0]["location"] == "Mountain View, CA, USA; London, UK"

    def test_title_filter_pass(self):
        jobs, _ = _fetch([LONDON_ENGINEER], allowlist=frozenset({"engineer"}), blocklist=frozenset())

        assert len(jobs) == 1

    def test_title_filter_reject_irrelevant(self):
        jobs, _ = _fetch([LONDON_ENGINEER], allowlist=frozenset({"trading"}), blocklist=frozenset())

        assert jobs == []

    def test_title_filter_reject_blocklist(self):
        jobs, _ = _fetch([LONDON_ENGINEER, PROGRAM_MANAGER, INTERN],
                         allowlist=frozenset(), blocklist=frozenset({"program manager", "intern"}))

        assert [j["title"] for j in jobs] == ["Research Engineer, Gemini, DeepMind"]

    def test_seen_url_skipped(self):
        seen = {f"{GOOGLE_CAREERS_RESULTS_URL}/111"}
        jobs, _ = _fetch([LONDON_ENGINEER, MULTI_LOCATION], seen_urls=seen,
                         allowlist=frozenset(), blocklist=frozenset())

        assert [j["url"] for j in jobs] == [f"{GOOGLE_CAREERS_RESULTS_URL}/222"]

    def test_http_error_returns_empty_and_logs_error(self, caplog):
        with patch("requests.get", side_effect=requests.HTTPError("429 Client Error: Too Many Requests")):
            jobs = fetch_jobs("DeepMind", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "429" in r.getMessage() for r in caplog.records)

    def test_missing_data_block_logs_error(self, caplog):
        """A captcha/'unusual traffic' page or layout change must not look like 'no jobs'."""
        with patch("requests.get", return_value=_resp("<html>Our systems have detected unusual traffic</html>")):
            jobs = fetch_jobs("DeepMind", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "No job data found" in r.getMessage() for r in caplog.records)

    def test_required_fields(self):
        jobs, _ = _fetch([LONDON_ENGINEER], allowlist=frozenset(), blocklist=frozenset())

        for field in ("title", "url", "location", "department", "content", "first_published"):
            assert field in jobs[0]
        assert jobs[0]["url"] == f"{GOOGLE_CAREERS_RESULTS_URL}/111"
        assert jobs[0]["first_published"] == "2026-10-13"

    def test_server_side_filters_sent(self):
        _, mock_get = _fetch([LONDON_ENGINEER])

        params = mock_get.call_args.kwargs["params"]
        assert params == {"company": "DeepMind", "location": "London", "page": 1}

    def test_paginates_until_total_reached(self):
        page1 = [_entry(str(i), f"Research Engineer {i}, DeepMind", ["London, UK"]) for i in range(20)]
        page2 = [_entry(str(i), f"Research Engineer {i}, DeepMind", ["London, UK"]) for i in range(20, 25)]
        responses = [_resp(_page_html(page1, 25)), _resp(_page_html(page2, 25))]

        with patch("requests.get", side_effect=responses) as mock_get, \
             patch("sources.google_careers.time.sleep") as mock_sleep:
            jobs = fetch_jobs("DeepMind", "London", allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 25
        assert [c.kwargs["params"]["page"] for c in mock_get.call_args_list] == [1, 2]
        assert mock_sleep.call_count == 1

    def test_stops_on_empty_page(self):
        """If total over-reports, an empty page ends pagination rather than looping."""
        responses = [_resp(_page_html([LONDON_ENGINEER], 50)), _resp(_page_html(None, 50))]

        with patch("requests.get", side_effect=responses) as mock_get, \
             patch("sources.google_careers.time.sleep"):
            jobs = fetch_jobs("DeepMind", "London", allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 1
        assert mock_get.call_count == 2

    def test_later_page_failure_keeps_earlier_results(self, caplog):
        page1 = [_entry(str(i), f"Research Engineer {i}, DeepMind", ["London, UK"]) for i in range(20)]
        responses = [_resp(_page_html(page1, 30)), requests.ConnectionError("reset")]

        with patch("requests.get", side_effect=responses), \
             patch("sources.google_careers.time.sleep"):
            jobs = fetch_jobs("DeepMind", "London", allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 20
        assert any("Failed to fetch page 2" in r.getMessage() for r in caplog.records)

    def test_page_cap_logs_warning(self, caplog):
        page = [_entry(str(i), f"Research Engineer {i}, DeepMind", ["London, UK"]) for i in range(20)]

        with patch("sources.google_careers._MAX_PAGES", 2), \
             patch("requests.get", side_effect=lambda *a, **k: _resp(_page_html(page, 10_000))), \
             patch("sources.google_careers.time.sleep"):
            fetch_jobs("DeepMind", "London", allowlist=frozenset(), blocklist=frozenset())

        assert any(r.levelname == "WARNING" and "Stopped after 2 pages" in r.getMessage() for r in caplog.records)


class TestParseEntry:
    def test_content_sections_ordered_and_html_stripped(self):
        job = _parse_entry(_entry("1", "Research Engineer, DeepMind", ["London, UK"],
                                  quals="<h3>Minimum qualifications:</h3><ul><li>PhD</li></ul>",
                                  about="<p>Gemini team.</p>", resp="<ul><li>Train models.</li></ul>"))

        content = job["content"]
        assert "<" not in content
        assert content.index("Qualifications") < content.index("About the job") < content.index("Responsibilities")
        assert "PhD" in content and "Gemini team." in content and "Train models." in content

    def test_content_truncated(self):
        job = _parse_entry(_entry("1", "Research Engineer, DeepMind", ["London, UK"], about="<p>" + "x" * 8000 + "</p>"))

        assert len(job["content"]) == 6000

    def test_empty_sections_omitted(self):
        job = _parse_entry(_entry("1", "Research Engineer, DeepMind", ["London, UK"], resp=""))

        assert "Responsibilities" not in job["content"]

    def test_missing_created_date_still_parses(self):
        job = _parse_entry(_entry("1", "Research Engineer, DeepMind", ["London, UK"], created=None))

        assert job["first_published"] is None

    def test_malformed_record_skipped_with_warning(self, caplog):
        assert _parse_entry(["only-an-id"]) is None
        assert any(r.levelname == "WARNING" and "unparseable" in r.getMessage() for r in caplog.records)

    def test_malformed_record_does_not_drop_the_rest(self):
        jobs, _ = _fetch([["broken"], LONDON_ENGINEER], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Research Engineer, Gemini, DeepMind"]


class TestMainDispatch:
    def test_config_entry_routes_to_source_and_sets_company(self):
        from main import _fetch_with_company_context
        company = {"name": "DeepMind", "source": "google_careers", "org": "DeepMind"}
        job = {"title": "Research Engineer, DeepMind", "url": "u", "location": "London, UK",
               "department": "", "content": "c"}

        with patch("main.google_careers_fetch", return_value=[job]) as mock_fetch:
            jobs = _fetch_with_company_context(company, set(), frozenset(), frozenset({"intern"}))

        assert jobs == [job]
        assert mock_fetch.call_args.args[0] == "DeepMind"
        assert mock_fetch.call_args.kwargs["blocklist"] == frozenset({"intern"})


class TestExtractResults:
    def test_picks_results_block_not_company_list(self):
        entries, total = _extract_results(_page_html([LONDON_ENGINEER], 34))

        assert total == 34
        assert entries[0][0] == "111"

    def test_none_entries_treated_as_empty(self):
        assert _extract_results(_page_html(None, 151)) == ([], 151)

    def test_no_block_returns_none(self):
        assert _extract_results("<html></html>") is None

    def test_corrupt_block_skipped(self):
        html = "<script>AF_initDataCallback({key: 'ds:1', hash: '2', data:[[1,2,, sideChannel: {}});</script>"
        assert _extract_results(html) is None

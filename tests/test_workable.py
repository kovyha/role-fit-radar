from unittest.mock import patch, MagicMock

import requests

from sources.workable import (
    WORKABLE_DETAIL_API,
    WORKABLE_LIST_API,
    _parse_stub,
    fetch_jobs,
)


def _stub(shortcode, title, cities, *, department=("Technology",), published="2026-11-12T00:00:00.000Z",
          remote=False, hidden=()):
    locations = [{"city": c, "country": "United Kingdom" if c == "London" else "United States",
                  "hidden": c in hidden} for c in cities]
    return {"id": hash(shortcode), "shortcode": shortcode, "title": title, "remote": remote,
            "location": locations[0] if locations else {}, "locations": locations,
            "department": list(department), "published": published, "state": "published"}


HEAD_OF_TRADING_SYSTEMS = _stub("AAA111", "Head of Trading Systems and Software Engineering", ["London"])
NY_DEVELOPER = _stub("BBB222", "Senior Developer", ["New York"])
MULTI_CITY = _stub("CCC333", "Execution Developer", ["New York", "London"])
LONDON_PM = _stub("DDD444", "Portfolio Manager - Oil & Refined Products", ["London"], department=("Investment",))
LONDON_ASSOCIATE = _stub("EEE555", "Associate, Trading Technology", ["London"])

DETAIL = {"description": "<p>About Caxton.</p>", "requirements": "<ul><li>Lead the team.</li></ul>", "benefits": ""}


def _resp(body):
    m = MagicMock()
    m.json.return_value = body
    m.raise_for_status.return_value = None
    return m


class _FakeBoard:
    """List POSTs return `pages` in turn, each but the last with a nextPage token; detail GETs return `details`."""

    def __init__(self, pages, details=None):
        self.pages = pages
        self.details = details or {}
        self.tokens_sent = []
        self.detail_calls = []

    def post(self, url, json=None, **kwargs):
        self.tokens_sent.append(json.get("token"))
        idx = len(self.tokens_sent) - 1
        page = self.pages[idx]
        if isinstance(page, Exception):
            raise page
        token = f"tok{idx + 1}" if idx + 1 < len(self.pages) else None
        return _resp({"total": sum(len(p) for p in self.pages if isinstance(p, list)), "results": page, "nextPage": token})

    def get(self, url, **kwargs):
        shortcode = url.rstrip("/").rsplit("/", 1)[-1]
        self.detail_calls.append(shortcode)
        detail = self.details.get(shortcode, DETAIL)
        if isinstance(detail, Exception):
            raise detail
        return _resp(detail)


def _fetch(pages, details=None, **kwargs):
    board = _FakeBoard(pages, details)
    with patch("sources.workable.requests.post", side_effect=board.post), \
         patch("sources.workable.requests.get", side_effect=board.get):
        jobs = fetch_jobs("caxton", "London", **kwargs)
    return jobs, board


class TestFetchJobs:
    def test_location_match(self):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS, NY_DEVELOPER]], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Head of Trading Systems and Software Engineering"]

    def test_secondary_location_matches(self):
        jobs, _ = _fetch([[MULTI_CITY]], allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["location"] == "New York, United States; London, United Kingdom"

    def test_title_filter_pass(self):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], allowlist=frozenset({"trading"}), blocklist=frozenset())

        assert len(jobs) == 1

    def test_title_filter_reject_irrelevant(self):
        jobs, board = _fetch([[LONDON_PM]], allowlist=frozenset({"engineering"}), blocklist=frozenset())

        assert jobs == []
        assert board.detail_calls == []

    def test_title_filter_reject_blocklist(self):
        jobs, board = _fetch([[HEAD_OF_TRADING_SYSTEMS, LONDON_ASSOCIATE]],
                             allowlist=frozenset({"trading"}), blocklist=frozenset({"associate"}))

        assert [j["title"] for j in jobs] == ["Head of Trading Systems and Software Engineering"]
        assert board.detail_calls == ["AAA111"]

    def test_seen_url_skipped_without_description_fetch(self):
        seen = {"https://apply.workable.com/caxton/j/AAA111/"}
        jobs, board = _fetch([[HEAD_OF_TRADING_SYSTEMS, MULTI_CITY]], seen_urls=seen,
                             allowlist=frozenset(), blocklist=frozenset())

        assert [j["url"] for j in jobs] == ["https://apply.workable.com/caxton/j/CCC333/"]
        assert board.detail_calls == ["CCC333"]

    def test_http_error_returns_empty_and_logs_error(self, caplog):
        with patch("sources.workable.requests.post", side_effect=requests.HTTPError("404 Client Error: Not Found")):
            jobs = fetch_jobs("nosuchaccount", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "404" in r.getMessage() for r in caplog.records)

    def test_required_fields(self):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], allowlist=frozenset(), blocklist=frozenset())

        job = jobs[0]
        assert set(job) == {"title", "url", "location", "department", "content", "first_published"}
        assert job["url"] == "https://apply.workable.com/caxton/j/AAA111/"
        assert job["location"] == "London, United Kingdom"
        assert job["department"] == "Technology"
        assert job["first_published"] == "2026-11-12"
        assert job["content"] == "About Caxton.\n\nRequirements\nLead the team."

    def test_pages_followed_with_next_page_token(self):
        page1 = [_stub(f"P1{i}", f"Trading Developer {i}", ["London"]) for i in range(10)]
        page2 = [_stub("P20", "Trading Developer 10", ["London"])]

        jobs, board = _fetch([page1, page2], allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 11
        assert board.tokens_sent == [None, "tok1"]

    def test_later_page_failure_keeps_earlier_results(self, caplog):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS], requests.ConnectionError("reset")],
                         allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 1
        assert any(r.levelname == "ERROR" and "page 2" in r.getMessage() for r in caplog.records)

    def test_unexpected_list_shape_logs_error(self, caplog):
        with patch("sources.workable.requests.post", return_value=_resp({"error": "rate limited"})):
            jobs = fetch_jobs("caxton", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "Unexpected job list shape" in r.getMessage() for r in caplog.records)

    def test_non_json_list_logs_error(self, caplog):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = ValueError("Expecting value")
        with patch("sources.workable.requests.post", return_value=resp):
            jobs = fetch_jobs("caxton", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "page 1" in r.getMessage() for r in caplog.records)

    def test_page_cap_logs_warning(self, caplog):
        page = [_stub("X1", "Trading Developer", ["London"])]
        endless = MagicMock(side_effect=lambda *a, **k: _resp({"results": page, "nextPage": "more"}))

        with patch("sources.workable._MAX_PAGES", 3), \
             patch("sources.workable.requests.post", endless), \
             patch("sources.workable.requests.get", return_value=_resp(DETAIL)):
            fetch_jobs("caxton", "London", allowlist=frozenset(), blocklist=frozenset())

        assert endless.call_count == 3
        assert any(r.levelname == "WARNING" and "Stopped after 3 pages" in r.getMessage() for r in caplog.records)

    def test_description_failure_keeps_job_with_empty_content(self, caplog):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], details={"AAA111": requests.Timeout("read timed out")},
                         allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "ERROR" and "Head of Trading Systems" in r.getMessage() for r in caplog.records)

    def test_unexpected_description_shape_logs_error(self, caplog):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], details={"AAA111": ["not", "a", "dict"]},
                         allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "ERROR" and "Unexpected description shape" in r.getMessage() for r in caplog.records)

    def test_empty_description_logs_warning(self, caplog):
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], details={"AAA111": {"description": "", "requirements": None}},
                         allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "WARNING" and "No description" in r.getMessage() for r in caplog.records)

    def test_content_includes_benefits_and_is_truncated(self):
        detail = {"description": "<p>" + "x" * 7000 + "</p>", "requirements": "", "benefits": "<p>Gym</p>"}
        jobs, _ = _fetch([[HEAD_OF_TRADING_SYSTEMS]], details={"AAA111": detail},
                         allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs[0]["content"]) == 6000

    def test_requests_hit_the_account_endpoints(self):
        _, board = _fetch([[HEAD_OF_TRADING_SYSTEMS]], allowlist=frozenset(), blocklist=frozenset())

        assert WORKABLE_LIST_API.format(account="caxton") == "https://apply.workable.com/api/v3/accounts/caxton/jobs"
        assert WORKABLE_DETAIL_API.format(account="caxton", shortcode="AAA111") == \
            "https://apply.workable.com/api/v2/accounts/caxton/jobs/AAA111"
        assert board.detail_calls == ["AAA111"]


class TestParseStub:
    def test_hidden_locations_ignored(self):
        job = _parse_stub("caxton", _stub("H1", "Trading Developer", ["New York", "London"], hidden=("New York",)))

        assert job["location"] == "London, United Kingdom"

    def test_remote_flag_added(self):
        job = _parse_stub("caxton", _stub("R1", "Trading Developer", ["London"], remote=True))

        assert job["location"] == "London, United Kingdom; Remote"

    def test_falls_back_to_single_location_field(self):
        stub = _stub("S1", "Trading Developer", ["London"])
        stub["locations"] = []

        assert _parse_stub("caxton", stub)["location"] == "London, United Kingdom"

    def test_missing_published_date(self):
        stub = _stub("D1", "Trading Developer", ["London"], published=None)

        assert _parse_stub("caxton", stub)["first_published"] is None

    def test_malformed_stub_skipped_with_warning(self, caplog):
        assert _parse_stub("caxton", {"title": "No shortcode"}) is None
        assert _parse_stub("caxton", {"shortcode": "X", "title": " "}) is None
        assert _parse_stub("caxton", "not a dict") is None
        assert any(r.levelname == "WARNING" and "unparseable" in r.getMessage() for r in caplog.records)

    def test_malformed_stub_does_not_drop_the_rest(self):
        jobs, _ = _fetch([[{"title": "broken"}, HEAD_OF_TRADING_SYSTEMS]], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Head of Trading Systems and Software Engineering"]


class TestMainDispatch:
    def test_config_entry_routes_to_source(self):
        from main import _fetch_with_company_context
        company = {"name": "Caxton Associates", "source": "workable", "account": "caxton"}
        job = {"title": "t", "url": "u", "location": "London", "department": "", "content": "c"}

        with patch("main.workable_fetch", return_value=[job]) as mock_fetch:
            jobs = _fetch_with_company_context(company, set(), frozenset({"trading"}), frozenset({"intern"}))

        assert jobs == [job]
        assert mock_fetch.call_args.args[0] == "caxton"
        assert mock_fetch.call_args.kwargs["blocklist"] == frozenset({"intern"})

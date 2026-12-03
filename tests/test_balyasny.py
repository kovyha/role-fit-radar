import json
import re
import urllib.parse
from datetime import date, timedelta
from unittest.mock import patch, MagicMock

import pytest
import requests

from sources.balyasny import (
    BALYASNY_AURA_URL,
    BALYASNY_SITE,
    _parse_record,
    _posted_date,
    fetch_jobs,
)


def _loc(name):
    return {"External_Name__c": name, "Id": f"loc-{name}"}


def _record(rec_id, title, locations, *, req="REQ1000", slug=None, department="Technology",
            posted="Posted 20 Days Ago", internal_name=None):
    """A job requisition in the shape searchJobRequisitions returns.

    locations: list of positions, each a list of city names — the first is the position's
    primary location, the rest its extra locations.
    """
    positions = []
    for names in locations:
        position = {"Id": f"pos-{rec_id}", "Location__r": _loc(names[0])}
        if len(names) > 1:
            position["Job_Requisition_Position_Locations__r"] = [{"Location__r": _loc(n)} for n in names[1:]]
        positions.append(position)
    return {
        "Id": rec_id,
        "Name": internal_name or title,
        "Publish_Title__c": title,
        "Department__c": department,
        "Experience_Level__c": "Experience Professionals",
        "Posted_Ago__c": posted,
        "Requisition_Number__c": req,
        "Job_Req_Title_in_URL__c": slug or re.sub(r"[^A-Za-z0-9]", "-", title),  # as the site slugs titles
        "Primary_Recruiter__r": {"Name": "A Recruiter"},
        "Job_Requisition_Positions__r": positions,
    }


LONDON_DEV = _record("a01", "Senior Quantitative Developer, Commodities", [["London"]], req="REQ8776")
MULTI_CITY = _record("a02", "Senior Low Latency C++ Developer", [["New York", "London", "Chicago"]], req="REQ8336",
                     slug="Senior-Low-Latency-C-plus-plus-Developer")
NY_ONLY = _record("a03", "Market Data Developer", [["New York"]], req="REQ8838")
LONDON_INTERN = _record("a04", "Quantitative Developer (Summer Internship)", [["London"]], req="REQ8000")
LONDON_LEGAL = _record("a05", "Associate General Counsel", [["London"]], req="REQ8809")


def _url(record):
    return f"{BALYASNY_SITE}/s/details?jobReq={record['Job_Req_Title_in_URL__c']}_{record['Requisition_Number__c']}"


def _aura_body(return_value, *, state="SUCCESS", errors=None, extra_actions=()):
    action = {"id": "1;a", "state": state, "returnValue": {"returnValue": return_value, "cacheable": False},
              "error": errors or []}
    return {"actions": [action, *extra_actions], "context": {"mode": "PROD"}}


def _resp(body):
    m = MagicMock()
    m.json.return_value = body
    m.raise_for_status.return_value = None
    return m


def _method(call):
    """The Apex method a mocked requests.post call asked for."""
    message = json.loads(call.kwargs["data"]["message"])
    return message["actions"][0]["params"]["method"]


class _FakeSite:
    """Routes POSTs by Apex method: the search returns `records`, getDescription returns `descriptions[id]`."""

    def __init__(self, records, descriptions=None):
        self.records = records
        self.descriptions = descriptions or {}

    def __call__(self, url, **kwargs):
        message = json.loads(kwargs["data"]["message"])
        params = message["actions"][0]["params"]
        if params["method"] == "searchJobRequisitions":
            return _resp(_aura_body(self.records))
        if params["method"] == "getDescription":
            rec_id = params["params"]["req"]
            desc = self.descriptions.get(rec_id, f"<p>Description for {rec_id}</p>")
            if isinstance(desc, Exception):
                raise desc
            return _resp(_aura_body({"Id": rec_id, "Description__c": desc}))
        raise AssertionError(f"unexpected Apex method {params['method']}")


def _fetch(records, descriptions=None, location="London", **kwargs):
    with patch("sources.balyasny.requests.post", side_effect=_FakeSite(records, descriptions)) as mock_post:
        jobs = fetch_jobs(location, **kwargs)
    return jobs, mock_post


class TestFetchJobs:
    def test_location_match(self):
        jobs, _ = _fetch([LONDON_DEV, NY_ONLY], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Senior Quantitative Developer, Commodities"]

    def test_secondary_location_matches(self):
        jobs, _ = _fetch([MULTI_CITY], allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 1
        assert jobs[0]["location"] == "New York, London, Chicago"

    def test_location_on_a_second_position_matches(self):
        record = _record("a06", "Execution and Trading Services", [["New York"], ["Hong Kong", "London"]])

        jobs, _ = _fetch([record], allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["location"] == "New York, Hong Kong, London"

    def test_title_filter_pass(self):
        jobs, _ = _fetch([LONDON_DEV], allowlist=frozenset({"developer"}), blocklist=frozenset())

        assert len(jobs) == 1

    def test_title_filter_reject_irrelevant(self):
        jobs, mock_post = _fetch([LONDON_LEGAL], allowlist=frozenset({"developer"}), blocklist=frozenset())

        assert jobs == []
        assert [_method(c) for c in mock_post.call_args_list] == ["searchJobRequisitions"]

    def test_title_filter_reject_blocklist(self):
        jobs, mock_post = _fetch([LONDON_DEV, LONDON_INTERN],
                                 allowlist=frozenset({"developer"}), blocklist=frozenset({"internship"}))

        assert [j["title"] for j in jobs] == ["Senior Quantitative Developer, Commodities"]
        assert [_method(c) for c in mock_post.call_args_list] == ["searchJobRequisitions", "getDescription"]

    def test_seen_url_skipped_without_description_fetch(self):
        jobs, mock_post = _fetch([LONDON_DEV, MULTI_CITY], seen_urls={_url(LONDON_DEV)},
                                 allowlist=frozenset(), blocklist=frozenset())

        assert [j["url"] for j in jobs] == [_url(MULTI_CITY)]
        description_ids = [json.loads(c.kwargs["data"]["message"])["actions"][0]["params"]["params"]["req"]
                           for c in mock_post.call_args_list if _method(c) == "getDescription"]
        assert description_ids == ["a02"]

    def test_http_error_returns_empty_and_logs_error(self, caplog):
        with patch("sources.balyasny.requests.post", side_effect=requests.HTTPError("503 Server Error")):
            jobs = fetch_jobs("London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "503" in r.getMessage() for r in caplog.records)

    def test_aura_error_state_logs_error(self, caplog):
        body = _aura_body(None, state="ERROR",
                          errors=[{"exceptionType": "System.QueryException", "message": "List has no rows"}])
        with patch("sources.balyasny.requests.post", return_value=_resp(body)):
            jobs = fetch_jobs("London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "returned ERROR: List has no rows" in r.getMessage()
                   for r in caplog.records)

    def test_non_json_response_logs_error(self, caplog):
        """Aura answers some failures (e.g. client out of sync) with a text body, not JSON."""
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
        with patch("sources.balyasny.requests.post", return_value=resp):
            jobs = fetch_jobs("London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "Failed to fetch the job list" in r.getMessage()
                   for r in caplog.records)

    def test_response_without_our_action_logs_error(self, caplog):
        with patch("sources.balyasny.requests.post", return_value=_resp({"actions": []})):
            jobs = fetch_jobs("London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "no result" in r.getMessage() for r in caplog.records)

    def test_unexpected_list_shape_logs_error(self, caplog):
        with patch("sources.balyasny.requests.post", return_value=_resp(_aura_body({"not": "a list"}))):
            jobs = fetch_jobs("London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "Unexpected job list shape" in r.getMessage()
                   for r in caplog.records)

    def test_extra_out_of_sync_action_ignored(self):
        """A stale-page notice can ride along as a second action; our result is still read."""
        coos = {"id": "COOSE", "coos": "This page has changes since the last refresh.", "state": "warning"}
        body = _aura_body([NY_ONLY], extra_actions=[coos])
        body["actions"].reverse()  # notice first: the result must be found by id, not position
        with patch("sources.balyasny.requests.post", return_value=_resp(body)):
            jobs = fetch_jobs("London", allowlist=frozenset(), blocklist=frozenset())

        assert jobs == []  # parsed fine; New York only, so filtered by location

    def test_description_failure_keeps_job_with_empty_content(self, caplog):
        jobs, _ = _fetch([LONDON_DEV, MULTI_CITY], descriptions={"a01": requests.ConnectionError("reset")},
                         allowlist=frozenset(), blocklist=frozenset())

        assert [j["content"] for j in jobs] == ["", "Description for a02"]
        assert any(r.levelname == "ERROR" and "Senior Quantitative Developer" in r.getMessage()
                   for r in caplog.records)

    def test_empty_description_logs_warning(self, caplog):
        jobs, _ = _fetch([LONDON_DEV], descriptions={"a01": ""}, allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == ""
        assert any(r.levelname == "WARNING" and "No description" in r.getMessage() for r in caplog.records)

    def test_required_fields(self):
        jobs, _ = _fetch([LONDON_DEV], allowlist=frozenset(), blocklist=frozenset())

        job = jobs[0]
        assert set(job) == {"title", "url", "location", "department", "content", "first_published"}
        assert job["url"] == _url(LONDON_DEV)
        assert job["location"] == "London"
        assert job["department"] == "Technology"
        assert job["content"] == "Description for a01"
        assert job["first_published"] == (date.today() - timedelta(days=20)).isoformat()

    def test_description_html_stripped_and_truncated(self):
        html = "<p>Build risk &amp; P&amp;L systems.</p><p>" + "x" * 8000 + "</p>"
        jobs, _ = _fetch([LONDON_DEV], descriptions={"a01": html}, allowlist=frozenset(), blocklist=frozenset())

        content = jobs[0]["content"]
        assert content.startswith("Build risk & P&L systems.\n")
        assert "<" not in content
        assert len(content) == 6000

    def test_request_is_a_guest_apex_call(self):
        _, mock_post = _fetch([], allowlist=frozenset(), blocklist=frozenset())

        call = mock_post.call_args
        assert call.args[0] == BALYASNY_AURA_URL
        data = call.kwargs["data"]
        assert data["aura.token"] == "null"
        assert json.loads(data["aura.context"])["app"] == "siteforce:communityApp"
        params = json.loads(data["message"])["actions"][0]["params"]
        assert params["classname"] == "BamJobRequisitionInfoDataService"
        assert params["params"]["site"] == "BAM Website"

    def test_malformed_record_does_not_drop_the_rest(self, caplog):
        jobs, _ = _fetch([{"Name": "broken"}, LONDON_DEV], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Senior Quantitative Developer, Commodities"]
        assert any(r.levelname == "WARNING" and "unparseable" in r.getMessage() for r in caplog.records)


class TestParseRecord:
    TODAY = date(2026, 12, 3)

    def test_public_title_preferred_over_internal_name(self):
        record = _record("a07", "Data Analyst, L/S Equities - Miami", [["Miami"]], internal_name="JROB - Data Analyst - Miami")

        assert _parse_record(record, self.TODAY)["title"] == "Data Analyst, L/S Equities - Miami"

    def test_falls_back_to_name_when_no_public_title(self):
        record = _record("a08", "Risk Engineer", [["London"]])
        record["Publish_Title__c"] = None

        assert _parse_record(record, self.TODAY)["title"] == "Risk Engineer"

    def test_url_built_from_slug_and_requisition_number(self):
        record = _record("a09", "Senior Software Engineer, Commodities Risk & PnL", [["London"]],
                         req="REQ8798", slug="Senior-Software-Engineer--Commodities-Risk---PnL")

        assert _parse_record(record, self.TODAY)["url"] == (
            f"{BALYASNY_SITE}/s/details?jobReq=Senior-Software-Engineer--Commodities-Risk---PnL_REQ8798")

    def test_unsafe_slug_characters_are_encoded(self):
        record = _record("a10", "Risk Engineer", [["London"]], slug="Risk&Engineer #1")

        url = _parse_record(record, self.TODAY)["url"]
        query = urllib.parse.urlparse(url).query
        assert urllib.parse.parse_qs(query) == {"jobReq": ["Risk&Engineer #1_REQ1000"]}

    def test_duplicate_locations_listed_once(self):
        record = _record("a11", "Risk Engineer", [["London", "New York"], ["London"]])

        assert _parse_record(record, self.TODAY)["location"] == "London, New York"

    def test_role_without_positions_has_empty_location(self):
        record = _record("a12", "Risk Engineer", [])

        assert _parse_record(record, self.TODAY)["location"] == ""

    @pytest.mark.parametrize("missing", ["Id", "Job_Req_Title_in_URL__c", "Requisition_Number__c"])
    def test_missing_identity_field_skipped_with_warning(self, missing, caplog):
        record = _record("a13", "Risk Engineer", [["London"]])
        del record[missing]

        assert _parse_record(record, self.TODAY) is None
        assert any(r.levelname == "WARNING" and "unparseable" in r.getMessage() for r in caplog.records)

    def test_blank_title_skipped(self):
        record = _record("a14", "Risk Engineer", [["London"]])
        record["Publish_Title__c"] = record["Name"] = "  "

        assert _parse_record(record, self.TODAY) is None

    def test_non_dict_record_skipped(self):
        assert _parse_record("not a record", self.TODAY) is None


class TestPostedDate:
    TODAY = date(2026, 12, 3)

    @pytest.mark.parametrize("text, expected", [
        ("Posted Today", "2026-12-03"),
        ("Posted Yesterday", "2026-12-02"),
        ("Posted 1 Day Ago", "2026-12-02"),
        ("Posted 20 Days Ago", "2026-11-13"),
        ("Posted 378 Days Ago", "2025-11-20"),
        ("Posted 30+ Days Ago", "2026-11-03"),
    ])
    def test_relative_dates(self, text, expected):
        assert _posted_date(text, self.TODAY) == expected

    @pytest.mark.parametrize("text", [None, "", "Posted recently"])
    def test_unrecognised_returns_none(self, text):
        assert _posted_date(text, self.TODAY) is None


class TestMainDispatch:
    def test_config_entry_routes_to_source(self):
        from main import _fetch_with_company_context
        company = {"name": "Balyasny", "source": "balyasny"}
        job = {"title": "Risk Engineer", "url": "u", "location": "London", "department": "Technology", "content": "c"}

        with patch("main.balyasny_fetch", return_value=[job]) as mock_fetch:
            jobs = _fetch_with_company_context(company, set(), frozenset({"engineer"}), frozenset({"intern"}))

        assert jobs == [job]
        assert mock_fetch.call_args.kwargs["allowlist"] == frozenset({"engineer"})
        assert mock_fetch.call_args.kwargs["blocklist"] == frozenset({"intern"})

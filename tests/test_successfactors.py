from unittest.mock import patch, MagicMock

import pytest
import requests

from sources.successfactors import _posted_date, fetch_jobs

BASE = "https://careers.nomura.com"


def _row(job_id, title, location="London, London, GB, EC4R 3AB", division="Global Markets"):
    """One results-table row, in the site's markup (desktop columns plus the phone-only duplicate)."""
    href = f"/Nomura/job/London-{title.replace(' ', '-')}-EC4R-3AB/{job_id}/"
    return f"""
    <tr class="data-row">
      <td class="colTitle"><span class="jobTitle hidden-phone"><a class="jobTitle-link" href="{href}">{title}</a></span>
        <div class="jobdetail-phone visible-phone"><span class="jobTitle visible-phone"><a class="jobTitle-link" href="{href}">{title}</a></span>
          <span class="jobFacility visible-phone">{division}</span><span class="jobLocation visible-phone"><span class="jobLocation"> {location} </span></span></div></td>
      <td class="colFacility hidden-phone"><span class="jobFacility">{division}</span></td>
      <td class="colLocation hidden-phone"><span class="jobLocation"> {location} </span></td>
    </tr>"""


def _results_page(rows, first=1, total=None):
    total = len(rows) if total is None else total
    label = f'<span class="paginationLabel">Results <b>{first} – {first + len(rows) - 1}</b> of <b>{total}</b></span>' if rows else ""
    return f"<html><body>{label}<table id='searchresults'><tbody>{''.join(rows)}</tbody></table></body></html>"


def _detail_page(body="<p>Job Title: Quant Trading Strats</p><p>Corporate Title: Vice President</p>",
                 posted="Thu Nov 20 07:00:00 UTC 2026"):
    meta = f'<meta itemprop="datePosted" content="{posted}">' if posted else ""
    desc = f'<span class="jobdescription" itemprop="description">{body}</span>' if body is not None else ""
    return f"<html><body><span itemprop='title'>t</span>{meta}{desc}</body></html>"


NO_RESULTS_PAGE = "<html><body><div class='alert'>Your search returned no results.</div></body></html>"

STRATS = _row("1442787800", "Quant Trading Strats - Vice President")
STRUCTURER = _row("1375202900", "Quantitative Structurer - Platform &amp; AI")
CONTROLLER = _row("1300000001", "EMEA Cost Controller (Associate)", division="Finance")
PARIS_ROW = _row("1300000002", "Quant Developer", location="Paris, FR")


def _resp(text, url=f"{BASE}/Nomura/search/"):
    m = MagicMock()
    m.text = text
    m.url = url
    m.raise_for_status.return_value = None
    return m


class _FakeSite:
    """Search GETs return `pages` in turn; job-page GETs return `details[job_id]` (or a default page)."""

    def __init__(self, pages, details=None):
        self.pages = list(pages)
        self.details = details or {}
        self.search_params = []
        self.detail_ids = []

    def __call__(self, url, params=None, **kwargs):
        if "/search/" in url:
            self.search_params.append(params)
            page = self.pages[len(self.search_params) - 1]
            if isinstance(page, Exception):
                raise page
            return _resp(page)
        job_id = url.rstrip("/").rsplit("/", 1)[-1]
        self.detail_ids.append(job_id)
        detail = self.details.get(job_id, _detail_page())
        if isinstance(detail, Exception):
            raise detail
        return _resp(detail, url)


def _fetch(pages, details=None, **kwargs):
    site = _FakeSite(pages, details)
    with patch("sources.successfactors.requests.get", side_effect=site):
        jobs = fetch_jobs("careers.nomura.com", "Nomura", "London", **kwargs)
    return jobs, site


class TestFetchJobs:
    def test_location_match(self):
        jobs, _ = _fetch([_results_page([STRATS, PARIS_ROW])], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Quant Trading Strats - Vice President"]

    def test_title_filter_pass(self):
        jobs, _ = _fetch([_results_page([STRATS])], allowlist=frozenset({"strats"}), blocklist=frozenset())

        assert len(jobs) == 1

    def test_title_filter_reject_irrelevant(self):
        jobs, site = _fetch([_results_page([CONTROLLER])], allowlist=frozenset({"strats"}), blocklist=frozenset())

        assert jobs == []
        assert site.detail_ids == []

    def test_title_filter_reject_blocklist(self):
        jobs, site = _fetch([_results_page([STRATS, CONTROLLER])],
                            allowlist=frozenset(), blocklist=frozenset({"associate"}))

        assert [j["title"] for j in jobs] == ["Quant Trading Strats - Vice President"]
        assert site.detail_ids == ["1442787800"]

    def test_seen_url_skipped_without_description_fetch(self):
        seen = {f"{BASE}/Nomura/job/London-Quant-Trading-Strats---Vice-President-EC4R-3AB/1442787800/"}
        jobs, site = _fetch([_results_page([STRATS, STRUCTURER])], seen_urls=seen,
                            allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Quantitative Structurer - Platform & AI"]
        assert site.detail_ids == ["1375202900"]

    def test_http_error_returns_empty_and_logs_error(self, caplog):
        with patch("sources.successfactors.requests.get", side_effect=requests.HTTPError("503 Server Error")):
            jobs = fetch_jobs("careers.nomura.com", "Nomura", "London")

        assert jobs == []
        assert any(r.levelname == "ERROR" and "503" in r.getMessage() for r in caplog.records)

    def test_required_fields(self):
        jobs, site = _fetch([_results_page([STRATS])], allowlist=frozenset(), blocklist=frozenset())

        job = jobs[0]
        assert set(job) == {"title", "url", "location", "department", "content", "first_published"}
        assert job["url"] == f"{BASE}/Nomura/job/London-Quant-Trading-Strats---Vice-President-EC4R-3AB/1442787800/"
        assert job["location"] == "London, London, GB, EC4R 3AB"
        assert job["department"] == "Global Markets"
        assert job["content"] == "Job Title: Quant Trading Strats\nCorporate Title: Vice President"
        assert job["first_published"] == "2026-11-20"
        assert site.search_params[0] == {"q": "", "locationsearch": "London", "startrow": 0}

    def test_entities_in_titles_decoded(self):
        jobs, _ = _fetch([_results_page([STRUCTURER])], allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["title"] == "Quantitative Structurer - Platform & AI"

    def test_paginates_by_startrow_until_total(self):
        page1 = [_row(str(i), f"Strats {i}") for i in range(100)]
        page2 = [_row(str(i), f"Strats {i}") for i in range(100, 130)]

        jobs, site = _fetch([_results_page(page1, 1, 130), _results_page(page2, 101, 130)],
                            allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 130
        assert [p["startrow"] for p in site.search_params] == [0, 100]

    def test_later_page_failure_keeps_earlier_results(self, caplog):
        page1 = [_row(str(i), f"Strats {i}") for i in range(100)]

        jobs, _ = _fetch([_results_page(page1, 1, 150), requests.ConnectionError("reset")],
                         allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 100
        assert any(r.levelname == "ERROR" and "page 2" in r.getMessage() for r in caplog.records)

    def test_no_results_page_is_not_an_error(self, caplog):
        jobs, _ = _fetch([NO_RESULTS_PAGE])

        assert jobs == []
        assert not [r for r in caplog.records if r.levelno >= 30]

    def test_unrecognised_page_logs_error(self, caplog):
        """A block page or redesign must not look like 'no jobs'."""
        jobs, _ = _fetch(["<html><body>Access denied</body></html>"])

        assert jobs == []
        assert any(r.levelname == "ERROR" and "No results table" in r.getMessage() for r in caplog.records)

    def test_missing_pagination_label_means_single_page(self):
        page = _results_page([STRATS]).replace('class="paginationLabel"', 'class="other"')

        jobs, site = _fetch([page], allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs) == 1
        assert len(site.search_params) == 1

    def test_page_cap_logs_warning(self, caplog):
        page = _results_page([STRATS], 1, 10_000)

        with patch("sources.successfactors._MAX_PAGES", 2):
            _fetch([page, page], allowlist=frozenset(), blocklist=frozenset())

        assert any(r.levelname == "WARNING" and "Stopped after 2 pages" in r.getMessage() for r in caplog.records)

    def test_row_without_link_skipped_with_warning(self, caplog):
        broken = '<tr class="data-row"><td class="colTitle">No link</td></tr>'

        jobs, _ = _fetch([_results_page([broken, STRATS])], allowlist=frozenset(), blocklist=frozenset())

        assert [j["title"] for j in jobs] == ["Quant Trading Strats - Vice President"]
        assert any(r.levelname == "WARNING" and "no job title link" in r.getMessage() for r in caplog.records)

    def test_department_column_variant(self):
        row = STRATS.replace("colFacility", "colDepartment").replace("jobFacility", "jobDepartment")

        jobs, _ = _fetch([_results_page([row])], allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["department"] == "Global Markets"

    def test_description_failure_keeps_job_with_empty_content(self, caplog):
        jobs, _ = _fetch([_results_page([STRATS])], details={"1442787800": requests.Timeout("read timed out")},
                         allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == "" and jobs[0]["first_published"] is None
        assert any(r.levelname == "ERROR" and "Quant Trading Strats" in r.getMessage() for r in caplog.records)

    def test_missing_description_logs_warning(self, caplog):
        jobs, _ = _fetch([_results_page([STRATS])], details={"1442787800": _detail_page(body=None, posted=None)},
                         allowlist=frozenset(), blocklist=frozenset())

        assert jobs[0]["content"] == "" and jobs[0]["first_published"] is None
        assert any(r.levelname == "WARNING" and "No description" in r.getMessage() for r in caplog.records)

    def test_description_truncated(self):
        jobs, _ = _fetch([_results_page([STRATS])], details={"1442787800": _detail_page(body="<p>" + "x" * 7000 + "</p>")},
                         allowlist=frozenset(), blocklist=frozenset())

        assert len(jobs[0]["content"]) == 6000


class TestPostedDate:
    @pytest.mark.parametrize("raw, expected", [
        ("Wed Sep 16 07:00:00 UTC 2026", "2026-09-16"),
        ("2026-11-20", "2026-11-20"),
        ("2026-11-20T07:00:00Z", "2026-11-20"),
    ])
    def test_recognised(self, raw, expected):
        assert _posted_date(raw) == expected

    @pytest.mark.parametrize("raw", ["", None, "next week"])
    def test_unrecognised(self, raw):
        assert _posted_date(raw) is None


class TestMainDispatch:
    def test_config_entry_routes_to_source(self):
        from main import _fetch_with_company_context
        company = {"name": "Nomura", "source": "successfactors", "host": "careers.nomura.com", "site": "Nomura"}
        job = {"title": "t", "url": "u", "location": "London", "department": "", "content": "c"}

        with patch("main.successfactors_fetch", return_value=[job]) as mock_fetch:
            jobs = _fetch_with_company_context(company, set(), frozenset({"strats"}), frozenset({"intern"}))

        assert jobs == [job]
        assert mock_fetch.call_args.args[:2] == ("careers.nomura.com", "Nomura")
        assert mock_fetch.call_args.kwargs["allowlist"] == frozenset({"strats"})

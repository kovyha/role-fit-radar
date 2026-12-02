import email
import email.header
import urllib.parse
from unittest.mock import patch


from config import CV_VARIANTS
from gmail import _ask_ai_url, _build_html, _build_plain, _select_cv_variant, send_summary


_BASE_JOB = {
    "title": "VP Electronic Trading",
    "company": "Acme Bank",
    "department": "Markets",
    "location": "London",
    "content": "Build low-latency execution infrastructure for equities and FX.",
}


def _make_job(**overrides) -> dict:
    return {**_BASE_JOB, **overrides}


class TestSelectCvVariant:
    def test_default_returns_main(self):
        assert _select_cv_variant(_make_job()) == "main"

    def test_ai_keyword_in_content(self):
        job = _make_job(content="Experience with large language models and LLM pipelines required.")
        assert _select_cv_variant(job) == "ai"

    def test_ai_keyword_in_title(self):
        job = _make_job(title="Director of Machine Learning")
        assert _select_cv_variant(job) == "ai"

    def test_ai_keyword_in_department(self):
        job = _make_job(department="Artificial Intelligence Research")
        assert _select_cv_variant(job) == "ai"

    def test_quant_keyword_in_content(self):
        job = _make_job(content="Develop quantitative risk models using Monte Carlo simulation.")
        assert _select_cv_variant(job) == "quant"

    def test_quant_keyword_in_title(self):
        job = _make_job(title="Quantitative Developer, Derivatives")
        assert _select_cv_variant(job) == "quant"

    def test_ai_takes_priority_over_quant(self):
        job = _make_job(
            content="Quant research team applying machine learning to derivatives pricing."
        )
        assert _select_cv_variant(job) == "ai"

    def test_case_insensitive(self):
        job = _make_job(content="DEEP LEARNING infrastructure for HFT.")
        assert _select_cv_variant(job) == "ai"


class TestAskAiUrl:
    def test_returns_claude_ai_base(self):
        url = _ask_ai_url(_BASE_JOB, "main")
        assert url.startswith("https://claude.ai/new?q=")

    def test_contains_cv_filename(self):
        for key, filename in CV_VARIANTS.items():
            url = _ask_ai_url(_BASE_JOB, key)
            decoded = urllib.parse.unquote(url)
            assert filename in decoded, f"Expected {filename} in URL for variant {key!r}"

    def test_contains_job_title(self):
        url = _ask_ai_url(_BASE_JOB, "main")
        decoded = urllib.parse.unquote(url)
        assert "VP Electronic Trading" in decoded

    def test_contains_job_content(self):
        url = _ask_ai_url(_BASE_JOB, "main")
        decoded = urllib.parse.unquote(url)
        assert "low-latency execution" in decoded

    def test_contains_company(self):
        url = _ask_ai_url(_BASE_JOB, "main")
        decoded = urllib.parse.unquote(url)
        assert "Acme Bank" in decoded

    def test_each_variant_produces_different_url(self):
        urls = {key: _ask_ai_url(_BASE_JOB, key) for key in CV_VARIANTS}
        assert len(set(urls.values())) == len(CV_VARIANTS)


_FAILED_JOB = {
    **_BASE_JOB,
    "title": "Head of Quantitative Research",
    "url": "https://example.com/job/failed",
    "sheet_url": "https://docs.google.com/spreadsheets/d/x/edit#gid=0&range=A10",
    "source": "greenhouse",
    "assessment_failed": True,
    "fit_score": 0,
    "recommendation": "Manual review needed",
    "reasoning": "Unterminated string starting at: line 12 column 16 (char 1893)",
}
_OK_JOB = {**_BASE_JOB, "url": "https://example.com/job/ok", "fit_score": 8, "recommendation": "Apply"}


def _sent_subject(mock_smtp) -> str:
    raw = mock_smtp.return_value.__enter__.return_value.sendmail.call_args.args[2]
    return str(email.header.make_header(email.header.decode_header(email.message_from_string(raw)["Subject"])))


class TestFailedAssessments:
    def test_html_banner_lists_failed_job(self):
        html = _build_html([_OK_JOB, _FAILED_JOB])
        assert "Assessment Failed" in html
        assert "1 Role(s) Need Manual Review" in html
        assert _FAILED_JOB["url"] in html
        assert _FAILED_JOB["sheet_url"] in html
        assert "Unterminated string" in html

    def test_html_no_banner_when_all_succeed(self):
        assert "Assessment Failed" not in _build_html([_OK_JOB])

    def test_plain_notice_lists_failed_job(self):
        plain = _build_plain([_OK_JOB, _FAILED_JOB])
        assert "ASSESSMENT FAILED — 1 role(s) need manual review" in plain
        assert _FAILED_JOB["url"] in plain

    def test_plain_no_notice_when_all_succeed(self):
        assert "ASSESSMENT FAILED" not in _build_plain([_OK_JOB])

    @patch("gmail.smtplib.SMTP_SSL")
    def test_subject_flags_failed_count(self, mock_smtp, monkeypatch):
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
        send_summary([_OK_JOB, _FAILED_JOB, {**_FAILED_JOB, "url": "https://example.com/job/f2"}])
        assert _sent_subject(mock_smtp).startswith("[2 ASSESS FAILED] ")

    @patch("gmail.smtplib.SMTP_SSL")
    def test_subject_unflagged_when_all_succeed(self, mock_smtp, monkeypatch):
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
        send_summary([_OK_JOB])
        assert "ASSESS FAILED" not in _sent_subject(mock_smtp)


class TestSourceIssues:
    ISSUES = [
        "DeepMind: Failed to fetch https://boards-api.greenhouse.io/v1/boards/deepmind/jobs: 404 Not Found",
        "BlackRock: Failed to discover location facets: 429 <Response [429]>",
    ]

    def test_html_banner_lists_each_issue(self):
        html = _build_html([], source_issues=self.ISSUES)
        assert "Source Issues — Results May Be Incomplete" in html
        assert "DeepMind: Failed to fetch" in html
        assert "BlackRock: Failed to discover" in html

    def test_html_banner_escapes_markup(self):
        html = _build_html([], source_issues=self.ISSUES)
        assert "&lt;Response [429]&gt;" in html
        assert "<Response [429]>" not in html

    def test_html_no_banner_without_issues(self):
        assert "Source Issues" not in _build_html([_OK_JOB])

    def test_plain_lists_each_issue(self):
        plain = _build_plain([], source_issues=self.ISSUES)
        assert "[SOURCE ISSUES — Results May Be Incomplete]" in plain
        assert f"  - {self.ISSUES[0]}" in plain
        assert f"  - {self.ISSUES[1]}" in plain

    @patch("gmail.smtplib.SMTP_SSL")
    def test_subject_flags_issue_count(self, mock_smtp, monkeypatch):
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
        send_summary([_OK_JOB], source_issues=self.ISSUES)
        assert _sent_subject(mock_smtp).startswith("[2 SOURCE ISSUE(S)] ")

    @patch("gmail.smtplib.SMTP_SSL")
    def test_subject_unflagged_without_issues(self, mock_smtp, monkeypatch):
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
        send_summary([_OK_JOB])
        assert "SOURCE ISSUE" not in _sent_subject(mock_smtp)


class TestRoleSummary:
    SUMMARY = "Builds low-latency FX execution algos in C++ for the e-trading desk."

    def test_html_shows_summary_under_title(self):
        html = _build_html([{**_OK_JOB, "role_summary": self.SUMMARY}])
        assert self.SUMMARY in html
        assert html.index(_OK_JOB["company"]) < html.index(self.SUMMARY) < html.index("Strengths:")

    def test_html_omits_summary_markup_when_missing(self):
        html = _build_html([_OK_JOB])
        assert "font-size:12px;color:#444" not in html

    def test_plain_shows_summary(self):
        plain = _build_plain([{**_OK_JOB, "role_summary": self.SUMMARY}])
        assert f"Summary:        {self.SUMMARY}" in plain


class TestScoreWorking:
    WORKING = "start 8 (track and seniority); −3 Pre-trade risk platforms <global> (core) = 5"

    def test_html_shows_escaped_working(self):
        html = _build_html([{**_OK_JOB, "score_working": self.WORKING}])
        assert "Score working:" in html
        assert "Pre-trade risk platforms &lt;global&gt; (core)" in html
        assert html.index("Gaps:") < html.index("Score working:")

    def test_html_omits_working_when_missing(self):
        assert "Score working:" not in _build_html([_OK_JOB])

    def test_plain_shows_working_before_verdict(self):
        plain = _build_plain([{**_OK_JOB, "score_working": self.WORKING}])
        assert f"Score working:  {self.WORKING}" in plain
        assert plain.index("Score working:") < plain.index("Verdict:")

    def test_plain_omits_working_when_missing(self):
        assert "Score working:" not in _build_plain([_OK_JOB])

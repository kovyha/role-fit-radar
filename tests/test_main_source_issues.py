"""
Tests that errors/warnings logged inside any source surface as source_issues.

Sources catch their own HTTP errors and return [], so main.py collects every
WARNING+ log line emitted during a fetch and passes it to send_summary. These
tests drive main.main() end-to-end with mocked sources to prove the capture is
generic — no per-source registration needed.
"""
import logging
from unittest.mock import patch

import pytest


_GH = {"name": "GreenCorp", "source": "greenhouse", "board": "greencorp"}
_ASHBY = {"name": "AshCorp", "source": "ashby", "org": "ashcorp"}


def _run_main(companies, **fetch_patches):
    """Run main.main() with all I/O mocked; return the source_issues passed to send_summary."""
    patches = [
        patch("main.COMPANIES", companies),
        patch("main.get_seen_urls", return_value=set()),
        patch("main.get_seen_title_company_keys", return_value={}),
        patch("main.get_profile", return_value="profile"),
        patch("main.assess_fit", return_value={"fit_score": 5, "recommendation": "Maybe"}),
        patch("main.append_jobs", return_value=[]),
    ]
    patches += [patch(f"main.{name}", side_effect=fn) for name, fn in fetch_patches.items()]
    with patch("main.send_summary") as mock_send:
        for p in patches:
            p.start()
        try:
            from main import main
            main()
        finally:
            for p in reversed(patches):
                p.stop()
    return mock_send.call_args[1]["source_issues"]


class TestSourceIssueCapture:

    def test_logged_error_in_source_is_surfaced(self):
        """The DeepMind case: source logs a 404 and returns [] — must reach the email."""
        def fetch(*a, **k):
            logging.getLogger("greenhouse").error("Failed to fetch https://x/deepmind/jobs: 404 Not Found")
            return []

        issues = _run_main([_GH], greenhouse_fetch=fetch)

        assert issues == ["GreenCorp: Failed to fetch https://x/deepmind/jobs: 404 Not Found"]

    def test_any_logger_name_is_captured(self):
        """A source added in future, with a logger name main.py has never seen, is still covered."""
        def fetch(*a, **k):
            logging.getLogger("some_brand_new_source").warning("429 Too Many Requests")
            return []

        issues = _run_main([_GH], greenhouse_fetch=fetch)

        assert issues == ["GreenCorp: 429 Too Many Requests"]

    def test_exception_escaping_source_is_surfaced(self):
        def fetch(*a, **k):
            raise RuntimeError("eFC blocked")

        issues = _run_main([_GH], greenhouse_fetch=fetch)

        assert len(issues) == 1
        assert issues[0].startswith("GreenCorp: ")
        assert "eFC blocked" in issues[0]

    def test_info_and_debug_not_captured(self):
        def fetch(*a, **k):
            log = logging.getLogger("greenhouse")
            log.info("  10 total · 10 seen · 0 new")
            log.debug("fetched(10): ...")
            return []

        assert _run_main([_GH], greenhouse_fetch=fetch) == []

    def test_clean_run_has_no_issues(self):
        assert _run_main([_GH], greenhouse_fetch=lambda *a, **k: []) == []

    def test_issues_attributed_to_the_right_company(self):
        def gh(*a, **k):
            logging.getLogger("greenhouse").error("gh broke")
            return []

        def ashby(*a, **k):
            logging.getLogger("ashby").error("ashby broke")
            return []

        issues = _run_main([_GH, _ASHBY], greenhouse_fetch=gh, ashby_fetch=ashby)

        assert issues == ["GreenCorp: gh broke", "AshCorp: ashby broke"]

    def test_repeated_messages_collapsed_with_count(self):
        def fetch(*a, **k):
            for _ in range(3):
                logging.getLogger("greenhouse").warning("Error extracting job card")
            return []

        issues = _run_main([_GH], greenhouse_fetch=fetch)

        assert issues == ["GreenCorp: Error extracting job card (×3)"]

    def test_many_distinct_messages_capped_per_source(self):
        def fetch(*a, **k):
            for i in range(8):
                logging.getLogger("greenhouse").error(f"Failed to fetch content for job {i}")
            return []

        issues = _run_main([_GH], greenhouse_fetch=fetch)

        assert len(issues) == 6  # 5 listed + 1 overflow line
        assert issues[-1] == "GreenCorp: …and 3 more issue(s) — see the run log"

    def test_unknown_source_type_is_flagged(self):
        issues = _run_main([{"name": "TypoCorp", "source": "workdya"}])

        assert issues == ["TypoCorp: Unknown source 'workdya' — not scanned"]

    def test_missing_config_key_is_flagged(self):
        """A new company entry missing a required key (e.g. 'board') surfaces, not crashes."""
        issues = _run_main([{"name": "NoBoard", "source": "greenhouse"}])

        assert len(issues) == 1
        assert issues[0].startswith("NoBoard: Fetch failed:")

    def test_warning_outside_fetch_not_captured(self):
        """Only lines emitted during a source fetch count — main-level warnings don't leak in."""
        with patch("main.get_profile", return_value=""):  # triggers 'Profile tab is empty' warning
            issues = _run_main([_GH], greenhouse_fetch=lambda *a, **k: [])

        assert issues == []


class TestGhaAnnotations:

    def test_annotations_emitted_on_actions(self, monkeypatch, capsys):
        from main import _emit_gha_annotations
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

        _emit_gha_annotations(["DeepMind: 404 at 100%\nsecond line"])

        out = capsys.readouterr().out
        assert out == "::warning title=Source issue::DeepMind: 404 at 100%25%0Asecond line\n"

    def test_no_annotations_outside_actions(self, monkeypatch, capsys):
        from main import _emit_gha_annotations
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

        _emit_gha_annotations(["DeepMind: 404"])

        assert capsys.readouterr().out == ""

    def test_write_and_notify_emits_annotations(self, monkeypatch, capsys):
        from main import _write_and_notify
        monkeypatch.setenv("GITHUB_ACTIONS", "true")

        with patch("main.send_summary"), patch("main.append_jobs"):
            _write_and_notify([], [], ["BlackRock: 429"])

        assert "::warning title=Source issue::BlackRock: 429" in capsys.readouterr().out


@pytest.fixture(autouse=True)
def _clean_collector():
    """Guard against leftover per-company state between tests."""
    from main import _issue_collector
    _issue_collector._by_company.clear()
    yield
    _issue_collector._by_company.clear()

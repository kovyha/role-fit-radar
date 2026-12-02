import json
import pytest
from unittest.mock import MagicMock, patch


SAMPLE_PROFILE = """Name: Ivy Yip
Role 1: Morgan Stanley — Executive Director (Nov 2021 – Apr 2026): EMEA Head of Benchmark Execution Services.
Role 2: Credit Suisse — Vice President (Sept 2013 – Nov 2021): Head of EMEA Algorithmic Execution Services Quant Development. Built Random Forest algo selection and Adaptive VWAP with K-means clustering, both in production.
Role 3: Citigroup — AVP (Aug 2006 – Apr 2013): Algorithmic Trading Product Strategist (APAC) / Senior Developer (EMEA)."""

SAMPLE_JOB = {
    "title": "Quant Developer — Execution Algos",
    "department": "Electronic Trading",
    "location": "London",
    "content": "Looking for a quant developer to build and enhance VWAP/TWAP execution algorithms in C++.",
    "url": "https://example.com/job/123",
    "company": "Test Bank",
    "source": "test",
}

VALID_RESPONSE = {
    "unmet_required_quals": [],
    "start_score": 9,
    "deductions": [],
    "key_strengths": "18 years in algo execution. Production VWAP and ML models at Credit Suisse.",
    "key_gaps": "No pure alpha research background.",
    "profile_rule_skip": "none",
    "reasoning": "Strong execution engineering fit across all three roles.",
}


@pytest.fixture(autouse=True)
def fake_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def scoring_constants(monkeypatch):
    """Pin the scoring constants so the tests don't depend on the local config.py."""
    monkeypatch.setattr("assessor.APPLY_THRESHOLD", 7)
    monkeypatch.setattr("assessor.NON_CORE_DEDUCTION_CAP", 2)


def _make_mock_response(response_text: str):
    mock_message = MagicMock()
    mock_message.content = [MagicMock(type="text", text=response_text)]
    return mock_message


def _get_system_text(call_args) -> str:
    system_blocks = call_args.kwargs["system"]
    return " ".join(b["text"] for b in system_blocks)


@patch("assessor._client")
def test_prompt_contains_anchor(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert "complete career history" in system, "Profile anchor instruction missing from system"
    assert "ALL listed roles" in system, "Profile anchor missing 'ALL listed roles' instruction"


@patch("assessor._client")
def test_prompt_contains_full_profile(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert "Credit Suisse" in system, "Credit Suisse role missing from system"
    assert "K-means" in system, "Adaptive VWAP / K-means detail missing from system"
    assert "Random Forest" in system, "Random Forest detail missing from system"
    assert "Citigroup" in system, "Citigroup role missing from system"


@patch("assessor._client")
def test_returns_parsed_fit_result(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["fit_score"] == 9
    assert result["recommendation"] == "Apply"


@patch("assessor._client")
def test_strips_markdown_fences(mock_client):
    fenced = f"```json\n{json.dumps(VALID_RESPONSE)}\n```"
    mock_client.messages.create.return_value = _make_mock_response(fenced)

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["fit_score"] == 9


@patch("assessor._client")
def test_returns_failure_dict_on_bad_json(mock_client):
    mock_client.messages.create.return_value = _make_mock_response("not valid json {{")

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["fit_score"] == 0
    assert result["recommendation"] == "Manual review needed"


@patch("assessor._client")
def test_ai_role_hint_injected(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    ai_job = {**SAMPLE_JOB, "title": "Senior AI Engineer"}
    assess_fit(ai_job, SAMPLE_PROFILE)

    prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
    assert "ASSESSMENT NOTE" in prompt
    assert "financial industry background" in prompt


@patch("assessor._client")
def test_non_ai_role_no_hint(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
    assert "ASSESSMENT NOTE" not in prompt


@patch("assessor._client")
def test_prompt_contains_required_quals_rubric(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert "SCORING RUBRIC" in system, "Required-quals rubric block missing from prompt"
    assert "unmet_required_quals" in system, "unmet_required_quals field missing from rubric"
    assert '"start_score"' in system and '"deductions"' in system, "start score / deductions missing from rubric"


def _assess_with(mock_client, **overrides):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps({**VALID_RESPONSE, **overrides}))
    from assessor import assess_fit
    return assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)


@patch("assessor._client")
def test_schema_requests_required_quals_evidence(mock_client):
    _assess_with(mock_client)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert '"required_quals_evidence"' in system
    assert '"last_hands_on_year"' in system
    assert "review/oversight" in system


@patch("assessor._client")
def test_prompt_bans_praise_and_requires_strength_citations(mock_client):
    _assess_with(mock_client)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert "no praising or intensifying adjectives" in system
    assert "exceptional" in system, "The observed offender should be named in the ban list"
    assert "every strength claim must cite the profile row" in system
    assert "[profile row] citation" in system, "key_strengths schema should require citations"


@patch("assessor._client")
def test_required_quals_evidence_passed_through(mock_client):
    evidence = [{"requirement": "Production C++", "evidence": "none", "last_hands_on_year": "none", "mode": "none"}]
    result = _assess_with(mock_client, required_quals_evidence=evidence)

    assert result["required_quals_evidence"] == evidence


def _make_truncated_response(response_text: str):
    mock_message = _make_mock_response(response_text)
    mock_message.stop_reason = "max_tokens"
    return mock_message


@patch("assessor._client")
def test_flags_failure_on_truncation_without_retry(mock_client):
    mock_client.messages.create.return_value = _make_truncated_response('{"key_gaps": "cut off')

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert mock_client.messages.create.call_count == 1
    assert result["assessment_failed"] is True
    assert result["fit_score"] == 0
    assert "truncated" in result["reasoning"]


@patch("assessor._client")
def test_reads_answer_after_thinking_block(mock_client):
    message = _make_mock_response(json.dumps(VALID_RESPONSE))
    message.content = [MagicMock(type="thinking", thinking=""), *message.content]
    mock_client.messages.create.return_value = message

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert "assessment_failed" not in result
    assert result["fit_score"] == VALID_RESPONSE["start_score"]


@patch("assessor._client")
def test_thinking_only_response_flags_failure(mock_client):
    message = _make_mock_response("")
    message.content = [MagicMock(type="thinking", thinking="")]
    mock_client.messages.create.return_value = message

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["assessment_failed"] is True
    assert "no text block" in result["reasoning"]


@patch("assessor._client")
def test_refusal_flags_failure_with_category(mock_client):
    message = _make_mock_response("")
    message.content = []
    message.stop_reason = "refusal"
    message.stop_details = MagicMock(category="frontier_llm")
    mock_client.messages.create.return_value = message

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["assessment_failed"] is True
    assert result["recommendation"] == "Manual review needed", "Declines must stay visible to reassess_failed"
    assert "Declined by model safety classifier (category: frontier_llm)" == result["reasoning"]


@patch("assessor._client")
def test_effort_sent_when_configured(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    with patch("assessor.ASSESSOR_EFFORT", "high"):
        assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert mock_client.messages.create.call_args.kwargs["output_config"] == {"effort": "high"}


@patch("assessor._client")
def test_effort_omitted_when_unset(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    with patch("assessor.ASSESSOR_EFFORT", None):
        assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert "output_config" not in mock_client.messages.create.call_args.kwargs


@patch("assessor._client")
def test_bad_json_flags_assessment_failed(mock_client):
    mock_client.messages.create.return_value = _make_mock_response("not valid json {{")

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["assessment_failed"] is True


@patch("assessor._client")
def test_schema_requests_role_summary(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert '"role_summary"' in system


@patch("assessor._client")
def test_role_summary_passed_through(mock_client):
    response = {**VALID_RESPONSE, "role_summary": "Builds VWAP/TWAP algos in C++ for the equities desk."}
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(response))

    from assessor import assess_fit
    result = assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert result["role_summary"] == response["role_summary"]


@patch("assessor._client")
def test_rubric_treats_uk_integrated_masters_as_masters(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    system = _get_system_text(mock_client.messages.create.call_args)
    assert "MEng" in system and "Master's-level" in system, "UK integrated Master's equivalence missing"
    assert "or related field" in system, "'or related field' allowance missing"
    assert "PhD requirement is not met by a Master's" in system, "PhD guard missing"


@pytest.mark.parametrize("content", ["", "   \n  ", None])
@patch("assessor._client")
def test_empty_jd_is_not_sent_to_model(mock_client, content, caplog):
    """A job with no description is returned as failed, tagged [EMPTY JD], without an API call."""
    import logging
    from assessor import EMPTY_JD_TAG, assess_fit

    with caplog.at_level(logging.WARNING):
        result = assess_fit({**SAMPLE_JOB, "content": content}, SAMPLE_PROFILE)

    mock_client.messages.create.assert_not_called()
    assert result["assessment_failed"] is True
    assert result["recommendation"] == "Manual review needed"
    assert result["fit_score"] == 0
    assert result["reasoning"].startswith(EMPTY_JD_TAG)
    assert any(r.levelno == logging.WARNING and EMPTY_JD_TAG in r.getMessage() for r in caplog.records)


@patch("assessor._client")
def test_short_jd_is_still_assessed(mock_client):
    """Only an empty description is refused: a short one is sent to the model as usual."""
    from assessor import assess_fit
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))

    result = assess_fit({**SAMPLE_JOB, "content": "Build execution algos in C++."}, SAMPLE_PROFILE)

    mock_client.messages.create.assert_called_once()
    assert "assessment_failed" not in result


# ── start score, deductions and labelling ──────────────────────────────────────────────────

def _deduction_response(start, points, rule="none", reasoning="Verdict.", **extra):
    return {
        "role_summary": "Execution technology lead.",
        "required_quals_evidence": [],
        "unmet_required_quals": [f"req {i}" for i in range(len(points))],
        "start_score": start,
        "deductions": [{"requirement": f"req {i}", "points": p, "reason": "why"} for i, p in enumerate(points)],
        "key_strengths": "S [Role 1]",
        "key_gaps": "G",
        "profile_rule_skip": rule,
        "reasoning": reasoning,
        **extra,
    }


def _assess_deductions(mock_client, response):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(response))
    from assessor import assess_fit
    return assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)


@patch("assessor._client")
def test_deductions_prompt_asks_for_start_score_and_deductions(mock_client):
    _assess_deductions(mock_client, _deduction_response(8, []))

    system = _get_system_text(mock_client.messages.create.call_args)
    assert '"start_score"' in system and '"deductions"' in system and '"profile_rule_skip"' in system
    assert "3 = core" in system and "2 = important" in system and "1 = secondary" in system
    assert "Check the profile's Exclusions row first" in system
    assert "Leading, owning or delivering a system counts as experience building it" in system
    assert "capped externally" not in system, "the retired count-based caps must not reappear"


@pytest.mark.parametrize("start, points, rule, reasoning, want_label, want_score", [
    (8, [3], "none", "", "Maybe", 5),                     # one core gap: shown
    (8, [3, 3], "none", "", "Skip", 2),                   # two core gaps: hidden
    (9, [2, 2, 1], "none", "", "Apply", 7),               # non-core gaps capped at -2
    (8, [], "Location", "", "Skip", 8),                    # a profile rule hides a high score
    (2, [], "none", "", "Skip", 2),                        # excluded role
    (4, [2], "none", "", "Skip", 2),                       # off-track and low
    (4, [], "none", "", "Maybe", 4),                       # off-track but no gaps: shown
    (6, [3, 2], "none", "", "Skip", 1),                    # on-track but score <= 2: hidden
    (6, [3], "none", "", "Maybe", 3),                      # on-track score 3: shown (when unsure, show)
    (8, [3, 3], "none", "MS-MIRROR: mirrors MS role", "Maybe", 2),  # MS-MIRROR never hidden
    (9, [], "none", "MS-MIRROR: global head of execution", "Apply", 9),  # ...and never lowered
])
@patch("assessor._client")
def test_deductions_labelling(mock_client, start, points, rule, reasoning, want_label, want_score):
    result = _assess_deductions(mock_client, _deduction_response(start, points, rule, reasoning or "Verdict."))

    assert result["recommendation"] == want_label
    assert result["fit_score"] == want_score
    assert result["core_gaps"] == sum(1 for p in points if p == 3)


@patch("assessor._client")
def test_deductions_working_itemises_each_gap(mock_client):
    result = _assess_deductions(mock_client, _deduction_response(9, [3, 2, 1, 1]))

    w = result["score_working"]
    assert w.startswith("start 9 (track and seniority)")
    assert "−3 req 0 (core)" in w and "−2 req 1 (important)" in w and "−1 req 2 (secondary)" in w
    assert "non-core gaps capped at −2 (from −4)" in w
    assert w.endswith("= 4")


@patch("assessor._client")
def test_deductions_working_shows_floor_and_profile_rule(mock_client):
    floored = _assess_deductions(mock_client, _deduction_response(4, [3, 3]))
    assert floored["fit_score"] == 1
    assert floored["score_working"].endswith("= -2, shown as 1")

    ruled = _assess_deductions(mock_client, _deduction_response(8, [], rule="Exclusions: pure quant research"))
    assert ruled["score_working"].endswith("; Skip by profile rule: Exclusions: pure quant research")


@patch("assessor._client")
def test_deduction_points_are_clamped_to_1_to_3(mock_client):
    result = _assess_deductions(mock_client, _deduction_response(9, [5, 0]))

    assert [d["points"] for d in result["deductions"]] == [3, 1]
    assert result["fit_score"] == 9 - 3 - 1


@patch("assessor._client")
def test_deductions_without_start_score_fails_cleanly(mock_client):
    response = _deduction_response(8, [])
    del response["start_score"]
    result = _assess_deductions(mock_client, response)

    assert result["assessment_failed"] is True
    assert result["recommendation"] == "Manual review needed"


@patch("assessor._client")
def test_request_has_explicit_timeout_for_long_outputs(mock_client):
    mock_client.messages.create.return_value = _make_mock_response(json.dumps(VALID_RESPONSE))
    from assessor import assess_fit
    assess_fit(SAMPLE_JOB, SAMPLE_PROFILE)

    assert mock_client.messages.create.call_args.kwargs["timeout"] == 600

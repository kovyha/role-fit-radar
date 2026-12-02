# assessor.py
# Uses the Claude API to assess fit between a job and the user's profile.
# Returns structured JSON: fit score, strengths, gaps, recommendation, reasoning.
#
# Scoring: the model sets a start score from the profile's Target Roles and Seniority rows
# (checking Exclusions first) and lists a deduction per unmet hard qualification (3 core,
# 2 important, 1 secondary). Python computes the score and applies a "when unsure, show it"
# labelling policy; the arithmetic is returned as score_working for the email and sheet.

import os
import json
import logging
import anthropic
from config import (
    CLAUDE_MODEL, ASSESSOR_MAX_TOKENS, ASSESSOR_EFFORT, KEYWORD_ASSESS_HINTS,
    APPLY_THRESHOLD, NON_CORE_DEDUCTION_CAP,
)

_client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
logger = logging.getLogger(__name__)

# Every source leaves a job's content empty when its description fetch fails. Such a job is
# not sent to the model, which would score it on its title alone: it is returned as failed
# ("Manual review needed", which scripts/reassess_failed.py re-fetches) with its reasoning
# starting with this tag, so these rows can be found in the sheet.
EMPTY_JD_TAG = "[EMPTY JD]"

# Above ~21K max_tokens the SDK refuses a non-streaming request unless it is given its own timeout.
_REQUEST_TIMEOUT_SECS = 600

# The Profile tab asks the model to start the reasoning with this marker for roles that
# mirror the Morgan Stanley role, and to keep them at Maybe or better for manual review.
MS_MIRROR_PREFIX = "MS-MIRROR:"

_DEDUCTION_KIND = {3: "core", 2: "important", 1: "secondary"}

_INTRO = (
    "You are assessing the fit between a candidate profile and a job description. "
    "Be direct and adversarial — surface real gaps, not just positives. Do not pad.\n\n"
    "Tone: you are assessing fit, not reviewing a CV. Use no praising or intensifying adjectives "
    "(e.g. exceptional, outstanding, world-class, impressive, strong, deep, extensive, proven) in any field. "
    "State what the candidate did and what the role needs, and let the facts carry the weight.\n\n"
    "Evidence: every strength claim must cite the profile row it comes from in square brackets, using the "
    "row's label (e.g. [Role 2], [AI / LLM Engineering]), and name the JD requirement it matches. "
    "Leave out any strength you cannot cite.\n\n"
    "Read the complete career history in the candidate profile. Draw on ALL listed roles "
    "when assessing strengths — recent roles reflect current scope but earlier roles may "
    "contain the deepest domain expertise.\n\n"
)

_RUBRIC = (
    "SCORING RUBRIC:\n"
    "1. List every qualification the ad asks for and mark each one hard or soft. Hard: listed under Minimum "
    "Qualifications, Required, Requirements, Must Have, or a required-skills list such as \"What you bring\" or "
    "\"Your present skillset\", or described as essential. Soft: preferred, nice-to-have, \"ideally\", \"a plus\" "
    "or bonus items; personal traits a CV cannot show (judgment, passion, interest, communication style); and "
    "duties from the responsibilities section, which are not qualifications. Traits are always soft, even where "
    "a profile rule promotes the list they sit in.\n"
    "2. For each hard qualification only, add an entry to \"required_quals_evidence\": quote the profile line "
    "that meets it (or \"none\"), give the year the candidate last did it hands-on (from the role dates; \"none\" "
    "if never hands-on), and say whether the evidence is hands-on or review/oversight. Leading, owning or "
    "delivering a system counts as experience building it; require hands-on evidence only when the qualification "
    "explicitly asks for hands-on coding or programming. A qualification that is only partly met counts as unmet.\n"
    "3. List every unmet hard qualification verbatim in \"unmet_required_quals\". Mention unmet soft ones in "
    "key_gaps only; they do not affect the score.\n"
    "   Degree equivalence: UK integrated Master's degrees (MEng, MSci, MMath, MPhys, MChem) are Master's-level "
    "qualifications (FHEQ Level 7), equivalent to an MS/MSc. They satisfy any Master's, MS, MSc, postgraduate or "
    "'advanced degree' level requirement — never describe such a candidate as lacking a Master's. Assess the "
    "subject separately: engineering, computer science, mathematics and physics count as quantitative STEM "
    "fields. Wording like 'or related field', 'or similar' or 'or equivalent' is satisfied by any adjacent STEM degree "
    "(e.g. an engineering or information-systems degree against a CS/Maths/Physics list). Only flag a subject gap "
    "when the JD requires a specific discipline with no such allowance (e.g. 'Master's in Finance'). "
    "A PhD requirement is not met by a Master's.\n"
    "4. Set \"start_score\" from track and seniority only, using the profile's Target Roles and Seniority rows: "
    "9 = a target track at target seniority with a direct domain match to the candidate's record; 8 = a target "
    "track at target seniority; 6 = an adjacent track, or one seniority level off; 4 = outside the target "
    "tracks; 2 = excluded by a profile rule. Check the profile's Exclusions row first: if the role falls under an "
    "exclusion (e.g. pure quant research requiring research origination), start_score is 2 and that row goes in "
    "\"profile_rule_skip\". Do not look at the qualifications when setting start_score.\n"
    "5. For each unmet hard qualification, add an entry to \"deductions\" with points and a one-line reason: "
    "3 = core: the job's main work depends on it (named in the title or the responsibilities); 2 = important: "
    "used regularly but not the centre of the job; 1 = secondary: peripheral, or a specific tool or threshold "
    "where the candidate has a close equivalent. Judge by how central the qualification is to the day-to-day "
    "job; use its position in the ad's list only to break ties. Soft gaps get no deduction.\n"
    "6. If a profile rule sets the Recommendation to Skip (e.g. Location, non-quant individual contributor "
    "roles, Exclusions), name that profile row in \"profile_rule_skip\"; otherwise write \"none\". The final "
    "score and recommendation are computed from start_score and the deductions.\n"
    "7. Call out any unmet hard qualifications, with their deductions, at the start of key_gaps.\n\n"
    "Respond ONLY with a JSON object. No preamble, no markdown, no backticks. Use exactly this structure:\n"
    "{\n"
    "  \"role_summary\": \"<max 40 words, neutral: what the role is — team/desk, core responsibilities, seniority, key tech or asset class. No fit judgement>\",\n"
    "  \"required_quals_evidence\": [{\"requirement\": \"<verbatim hard qualification>\", "
    "\"evidence\": \"<profile line that meets it, or none>\", \"last_hands_on_year\": \"<YYYY or none>\", "
    "\"mode\": \"<hands-on / review/oversight / none>\"}, ...],\n"
    "  \"unmet_required_quals\": [\"<verbatim hard qualification that is unmet>\", ...],\n"
    "  \"start_score\": <integer 2-9>,\n"
    "  \"deductions\": [{\"requirement\": \"<verbatim unmet hard qualification>\", \"points\": <1, 2 or 3>, "
    "\"reason\": \"<one line>\"}, ...],\n"
    "  \"key_strengths\": \"<2-3 sentences on the closest matches, each claim ending with its [profile row] citation>\",\n"
    "  \"key_gaps\": \"<2-3 sentences on most significant gaps or risks>\",\n"
    "  \"profile_rule_skip\": \"<profile row that sets Skip, or none>\",\n"
    "  \"reasoning\": \"<1-2 sentences overall verdict>\"\n"
    "}"
)


def _score_and_label(result: dict) -> None:
    """
    Score = start_score − 3 per core gap − other gaps (capped at NON_CORE_DEDUCTION_CAP in total).

    Labelling leans towards showing a role: it is hidden only for a profile-rule Skip, an excluded
    role (start_score 2 or less), two or more core gaps, an off-track role (start_score 4 or less)
    scoring 3 or less, or any score of 2 or less. Otherwise it is shown: Apply at APPLY_THRESHOLD,
    else Maybe. MS-MIRROR roles are never hidden.
    """
    deductions = result.get("deductions") or []
    for d in deductions:
        d["points"] = min(3, max(1, int(d.get("points", 0))))
    core = sum(1 for d in deductions if d["points"] == 3)
    other = sum(d["points"] for d in deductions if d["points"] < 3)
    start = int(result["start_score"])
    raw = start - 3 * core - min(other, NON_CORE_DEDUCTION_CAP)
    score = max(1, min(10, raw))
    rule = str(result.get("profile_rule_skip") or "none").strip()
    rule_skip = rule.lower() not in ("", "none")

    if rule_skip or start <= 2 or core >= 2:
        label = "Skip"
    elif (start <= 4 and score <= 3) or score <= 2:
        label = "Skip"
    else:
        label = "Apply" if score >= APPLY_THRESHOLD else "Maybe"
    if result.get("reasoning", "").startswith(MS_MIRROR_PREFIX) and label == "Skip":
        label = "Maybe"

    working = [f"start {start} (track and seniority)"]
    working += [f"−{d['points']} {d.get('requirement', '')} ({_DEDUCTION_KIND[d['points']]})" for d in deductions]
    if other > NON_CORE_DEDUCTION_CAP:
        working.append(f"non-core gaps capped at −{NON_CORE_DEDUCTION_CAP} (from −{other})")
    total = f"= {score}" if raw == score else f"= {raw}, shown as {score}"
    result["score_working"] = "; ".join(working) + f" {total}" + (f"; Skip by profile rule: {rule}" if rule_skip else "")
    result["fit_score"] = score
    result["core_gaps"] = core
    result["recommendation"] = label


def assess_fit(job: dict, profile: str) -> dict:
    """
    Ask Claude to assess how well a job matches the user's profile.

    Args:
        job:     Job dict with keys: title, url, location, department, content
        profile: User profile as plain text read from the Profile sheet tab

    Returns:
        Dict with keys: role_summary, required_quals_evidence, unmet_required_quals, start_score,
        deductions, core_gaps, fit_score, key_strengths, key_gaps, profile_rule_skip, recommendation,
        reasoning and score_working (the score's arithmetic).
    """

    if not (job.get("content") or "").strip():
        reason = f"{EMPTY_JD_TAG} No job description retrieved — not sent for assessment"
        logger.warning("[assessor] %s: %s", job["title"], reason)
        return _failed_result(reason)

    title_lower = job["title"].lower()
    hints = [
        hint
        for keywords, hint in KEYWORD_ASSESS_HINTS
        if any(kw in title_lower for kw in keywords)
    ]
    hint_block = ("\n\nASSESSMENT NOTE: " + " ".join(hints)) if hints else ""

    system_text = _INTRO + f"CANDIDATE PROFILE:\n{profile}\n\n" + _RUBRIC

    prompt = f"""Assess the fit for the following role.{hint_block}

JOB TITLE: {job['title']}
DEPARTMENT: {job['department']}
LOCATION: {job['location']}

JOB DESCRIPTION:
{job['content']}"""

    # Effort is only sent when configured: Haiku 4.5 rejects it, Haiku 5.5+ uses it to set thinking depth
    effort_kwargs = {"output_config": {"effort": ASSESSOR_EFFORT}} if ASSESSOR_EFFORT else {}

    try:
        message = _client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=ASSESSOR_MAX_TOKENS,
            timeout=_REQUEST_TIMEOUT_SECS,
            system=[{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": prompt}],
            **effort_kwargs,
        )

        # A truncated response leaves the JSON cut off mid-string; report that
        # directly rather than surfacing an opaque JSONDecodeError.
        if message.stop_reason == "max_tokens":
            raise ValueError(f"Response truncated at ASSESSOR_MAX_TOKENS={ASSESSOR_MAX_TOKENS} — JSON incomplete")
        if message.stop_reason == "refusal":
            category = getattr(getattr(message, "stop_details", None), "category", None)
            raise ValueError(f"Declined by model safety classifier (category: {category})")

        # Models that think return thinking blocks before the answer, so find the text block by type
        text = next((b.text for b in message.content if b.type == "text"), None)
        if text is None:
            raise ValueError("Response contained no text block")
        raw = text.strip()

        # Strip accidental markdown fences if present
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()

        result = json.loads(raw)
        _score_and_label(result)

        return result

    except Exception as e:
        logger.error("[assessor] Failed to assess %s: %s", job['title'], e)
        return _failed_result(str(e))


def _failed_result(reason: str) -> dict:
    """Result for a role that was not assessed; listed in the digest's Assessment Failed banner."""
    return {
        "assessment_failed": True,
        "fit_score": 0,
        "key_strengths": "Assessment failed",
        "key_gaps": "Assessment failed",
        "recommendation": "Manual review needed",
        "reasoning": reason,
    }

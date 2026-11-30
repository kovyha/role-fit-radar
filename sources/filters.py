import logging
import re
from collections import Counter

from config import TITLE_TERMS, TITLE_BLOCKLIST

# Term syntax (allowlist and blocklist):
#   "quant"    plain        — substring anywhere ('quantitative' matches)
#   " ai "     space-padded — whole word only ('AI Engineer', 'Head of AI, Trading'; not 'retail')
#   "*ai*"     glob-wrapped — blocklist only: blocks when the term appears solely inside larger
#                             words ('training', 'html'), never when it also stands alone
# Any non-alphanumeric character counts as a word boundary, so "AI," "(AI)" "AI/ML" "Pre-Training"
# split into words the same way as spaces do.

_NON_WORD = re.compile(r"[\W_]+")


def _forms(title: str) -> tuple[str, str]:
    """Return (raw, words): the space-padded lowercase title, and the same with punctuation → spaces."""
    lower = title.lower()
    return f" {lower} ", " " + _NON_WORD.sub(" ", lower).strip() + " "


def _contains(term: str, raw: str, words: str) -> bool:
    # raw keeps terms containing punctuation working (e.g. "c++"); words gives punctuation-as-boundary
    return term in raw or term in words


def _block_reason(title: str, blocklist: frozenset) -> str | None:
    raw, words = _forms(title)
    for term in blocklist or frozenset():
        if len(term) > 2 and term[0] == "*" and term[-1] == "*":
            bare = term[1:-1]
            if bare in words and f" {bare} " not in words:
                embedding = next((w for w in words.split() if bare in w), bare)
                return f"blocklist: {term} in '{embedding}'"
        elif _contains(term, raw, words):
            return f"blocklist: {term.strip()}"
    return None


def passes_local_filter(title: str, allowlist: frozenset, blocklist: frozenset) -> bool:
    """Return True if title passes the allowlist (empty = skip check) and the blocklist.

    See the term syntax notes at the top of this module.
    """
    return explain_filter_result(title, allowlist, blocklist) is None


def explain_filter_result(title: str, allowlist: frozenset | None, blocklist: frozenset) -> str | None:
    """Return None if the title passes, or a human-readable reason string if blocked.

    Checks blocklist before allowlist so the more specific reason surfaces when both fail.
    """
    reason = _block_reason(title, blocklist)
    if reason:
        return reason

    raw, words = _forms(title)
    if allowlist and not any(_contains(term, raw, words) for term in allowlist):
        return "not in allowlist"

    return None


def search_keywords(terms) -> list[str]:
    """Filter terms → keywords for a server-side search: whole-word padding stripped, sorted, de-duplicated."""
    return sorted({t.strip() for t in terms if t.strip()})


def _blocked_reasons(blocked: list[tuple[str, str]]) -> str:
    """Return compact aggregated blocklist reasons: 'analyst×3, graduate×1'."""
    counts: Counter = Counter()
    for _, reason in blocked:
        term = reason.removeprefix("blocklist: ").split(" in '")[0]
        counts[term] += 1
    return ", ".join(f"{r}×{n}" if n > 1 else r for r, n in counts.most_common())


def log_filter_debug(
    logger: logging.Logger,
    fetched: list[str],
    blocked: list[tuple[str, str]],
    kept: list[str],
    total: int = 0,
    seen: int = 0,
    new: int | None = None,
) -> None:
    """Emit a compact INFO summary, plus verbose DEBUG breakdown with --debug."""
    n_new = (len(kept) - seen) if new is None else new
    if not total and not fetched and not blocked and not seen and not n_new:
        return

    parts: list[str] = []
    if total:
        parts.append(f"{total} total")
    if blocked:
        parts.append(f"{len(blocked)} blocked ({_blocked_reasons(blocked)})")
    if seen:
        parts.append(f"{seen} seen")
    parts.append(f"{n_new} new")
    logger.info("  " + " · ".join(parts))

    if logger.isEnabledFor(logging.DEBUG):
        if fetched:
            logger.debug(f"  fetched({len(fetched)}): {' | '.join(fetched)}")
        if blocked:
            logger.debug(f"  blocked({len(blocked)}): {' | '.join(f'{t} ({r})' for t, r in blocked)}")
        if kept:
            logger.debug(f"    kept({len(kept)}): {' | '.join(kept)}")


def is_relevant_title(title: str) -> bool:
    return passes_local_filter(title, TITLE_TERMS, TITLE_BLOCKLIST)

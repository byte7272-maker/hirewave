"""ATS keyword analysis — extraction, coverage scoring, gap detection.

Applicant Tracking Systems rank resumes partly on keyword overlap with the job
description. These helpers extract the salient keywords from a posting and
measure how well a resume covers them, driving the "keyword injection" feature
and the resume's ``ats_score``.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Iterable

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]{1,}")

# Small, dependency-free stopword list — enough to strip obvious noise.
_STOPWORDS = frozenset(
    """
    a an and are as at be by for from has have in is it its of on or that the to
    with we you your our their they will would can could should must may our us
    this these those job role work working experience years year team teams
    company companies including etc using use used ability able strong excellent
    good great across who what when where which while about into over under more
    most other others any all new via per plus etc also within without
    """.split()
)

# Multi-word technical phrases worth keeping intact.
_KNOWN_PHRASES = (
    "machine learning",
    "deep learning",
    "data science",
    "project management",
    "product management",
    "continuous integration",
    "public cloud",
    "unit testing",
    "natural language processing",
    "computer vision",
    "rest api",
    "ci/cd",
)


def _normalize(text: str) -> str:
    return text.lower()


def extract_keywords(text: str, *, top_n: int = 25) -> list[str]:
    """Return the most salient keywords/phrases in *text*, ranked by frequency.

    Multi-word technical phrases are detected first; remaining single tokens are
    filtered against a stopword list and short-length noise.
    """
    lowered = _normalize(text)
    phrases_found: list[str] = []
    working = lowered
    for phrase in _KNOWN_PHRASES:
        if phrase in working:
            phrases_found.append(phrase)
            working = working.replace(phrase, " ")

    tokens = [t for t in _WORD.findall(working) if t not in _STOPWORDS and len(t) > 2]
    counts = Counter(tokens)

    ranked = [w for w, _ in counts.most_common()]
    # Phrases first (high signal), then single-token keywords, de-duplicated.
    ordered: list[str] = []
    seen: set[str] = set()
    for kw in phrases_found + ranked:
        if kw not in seen:
            seen.add(kw)
            ordered.append(kw)
        if len(ordered) >= top_n:
            break
    return ordered


def _covered(keyword: str, haystack: str) -> bool:
    return keyword in haystack


def missing_keywords(resume_text: str, job_keywords: Iterable[str]) -> list[str]:
    """Keywords present in the job but absent from the resume text."""
    hay = _normalize(resume_text)
    return [kw for kw in job_keywords if not _covered(kw, hay)]


def ats_score(resume_text: str, job_keywords: list[str]) -> float:
    """Percentage (0-100) of job keywords covered by the resume text."""
    if not job_keywords:
        return 100.0
    hay = _normalize(resume_text)
    covered = sum(1 for kw in job_keywords if _covered(kw, hay))
    return round(100.0 * covered / len(job_keywords), 1)


def requirement_keywords(requirements: Iterable[str]) -> list[str]:
    """Turn a requirements list into the salient keywords to score coverage against.

    A requirement is often a whole SENTENCE ("5+ years of experience with Python and
    distributed systems"), which never substring-matches a résumé — so scoring the raw string
    tanks coverage and surfaces sentences as "missing keywords". Instead:

    * a short, keyword-sized requirement (<=3 words — e.g. a mined skill or a terse "Python")
      is kept verbatim, preserving the existing contract and its casing;
    * a longer sentence is reduced to the **concrete skills** it names, via the curated skill
      lexicon (so "Python", "distributed systems" are kept and "5+ years of experience with"
      filler is dropped); a sentence that names no concrete skill is a soft requirement and
      contributes no hard keyword.

    De-duplicated case-insensitively, first-seen order and casing preserved."""
    from jobsearch.engines.sourcing.skills import extract_skills

    out: list[str] = []
    seen: set[str] = set()

    def _add(kw: str) -> None:
        k = (kw or "").strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)

    for req in requirements or []:
        req = (req or "").strip()
        if not req:
            continue
        if len(req.split()) <= 3:
            _add(req)
        else:
            for skill in extract_skills(req):
                _add(skill)
    return out


def effective_requirements(requirements: Iterable[str], description: str = "") -> list[str]:
    """The requirement list to score keyword coverage against, with a fallback.

    Many ingested postings carry no usable parsed ``requirements`` (the body was never
    captured into them, or they're all soft sentences naming no concrete skill). In that
    case keyword-gap analysis would silently do nothing. So when the requirements yield no
    concrete keywords, fall back to the skills mined from the job **description** — giving
    real signal from the posting text the user is actually targeting.

    Returns the original requirements when they're usable, else description-mined skills,
    else an empty list (nothing to score — honest silence, not a fabricated gap)."""
    reqs = [r for r in (requirements or []) if (r or "").strip()]
    if requirement_keywords(reqs):
        return reqs
    from jobsearch.engines.sourcing.skills import extract_skills

    return extract_skills(description or "", limit=15)


def requirement_coverage(resume_text: str, requirements: Iterable[str]) -> tuple[float, list[str]]:
    """(coverage %, missing keywords) of a résumé against a job's requirements, matched on the
    salient keywords from :func:`requirement_keywords` rather than whole-sentence containment.
    No concrete requirement keywords → fully covered (nothing hard to miss)."""
    kws = requirement_keywords(requirements)
    if not kws:
        return 100.0, []
    hay = _normalize(resume_text)
    # match case-insensitively (kws keep their display casing, e.g. "Python"); report the
    # missing ones with that original casing.
    missing = [kw for kw in kws if not _covered(kw.lower(), hay)]
    covered = len(kws) - len(missing)
    return round(100.0 * covered / len(kws), 1), missing

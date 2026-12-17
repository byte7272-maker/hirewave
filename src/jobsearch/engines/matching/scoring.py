"""Scoring primitives for job matching.

A composite ``match_score`` in ``[0, 100]`` blends five normalized components:

* **semantic**  — cosine similarity of job vs. profile embeddings
* **skills**    — overlap of profile skills with the posting's requirements
* **location**  — remote/location-preference fit
* **salary**    — overlap of the posting's pay band with the user's target
* **seniority** — match of stated seniority to the posting's implied level

Weights are per-user and adjustable by the feedback loop (section 6.3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from jobsearch.models import JobPosting, UserProfile, VerificationResult
from jobsearch.models.common import utcnow

_SENIORITY_RANK = {
    "intern": 0,
    "junior": 1,
    "associate": 1,
    "mid": 2,
    "intermediate": 2,
    "senior": 3,
    "lead": 4,
    "staff": 4,
    "principal": 5,
    "director": 6,
}

_SENIORITY_HINTS = {
    "intern": ["intern", "internship"],
    "junior": ["junior", "entry level", "entry-level", "graduate"],
    "mid": ["mid", "intermediate"],
    "senior": ["senior", "sr."],
    "lead": ["lead", "team lead"],
    "staff": ["staff"],
    "principal": ["principal"],
    "director": ["director", "head of", "vp", "vice president"],
}


@dataclass
class MatchWeights:
    semantic: float = 0.45
    skills: float = 0.30
    location: float = 0.10
    salary: float = 0.08
    seniority: float = 0.05
    recency: float = 0.02  # a light nudge toward fresher postings

    def normalized(self) -> "MatchWeights":
        total = (self.semantic + self.skills + self.location + self.salary
                 + self.seniority + self.recency)
        if total <= 0:
            return MatchWeights()
        return MatchWeights(
            semantic=self.semantic / total,
            skills=self.skills / total,
            location=self.location / total,
            salary=self.salary / total,
            seniority=self.seniority / total,
            recency=self.recency / total,
        )


@dataclass
class MatchBreakdown:
    semantic: float = 0.0
    skills: float = 0.0
    location: float = 0.0
    salary: float = 0.0
    seniority: float = 0.0
    recency: float = 0.5  # neutral when the posting age is unknown

    def composite(self, weights: MatchWeights) -> float:
        w = weights.normalized()
        raw = (
            self.semantic * w.semantic
            + self.skills * w.skills
            + self.location * w.location
            + self.salary * w.salary
            + self.seniority * w.seniority
            + self.recency * w.recency
        )
        return round(calibrate_fit(100.0 * max(0.0, min(1.0, raw))), 1)


# --- fit calibration + one shared verdict scale -------------------------------
# The blended raw score compresses into roughly [28, 85] on a 0-100 scale: semantic
# similarity floors well above 0 for any text (``(cos+1)/2`` maps unrelated cos≈0 to
# 0.5), and the component maxima for even excellent matches sit ~0.7-0.8, so nothing
# reaches the extremes. A raw 55-60 therefore isn't a "strong" fit — it's the middle of
# the real distribution. We stretch that working band across the full 0-100 so the
# DISPLAYED number matches the sense of fit: a strong match reads 80+, a moderate one
# ~50, a weak one <40. The map is linear and monotonic, so ranking order is unchanged.
_CAL_FLOOR = 28.0  # raw at/below which fit is effectively 0 (noise floor of the blend)
_CAL_CEIL = 85.0   # raw at/above which fit is ~100 (an exceptional blend across signals)


def calibrate_fit(raw100: float) -> float:
    """Map a raw blended score (0-100, compressed into ~[28,85]) onto a full-range,
    intuitive 0-100 where a strong fit reads 80+. Monotonic → preserves ranking."""
    return 100.0 * max(0.0, min(1.0, (raw100 - _CAL_FLOOR) / (_CAL_CEIL - _CAL_FLOOR)))


#: ONE fit scale, used by the dashboard count AND the per-job verdict, so "strong"
#: means the same thing everywhere (they used to disagree: dashboard ≥60 vs job ≥75).
STRONG_FIT = 80.0
SOLID_FIT = 60.0
MODERATE_FIT = 40.0


def fit_verdict(score: float) -> tuple[str, str]:
    """(verdict word, friendly lead-in) for a calibrated 0-100 fit score — upbeat,
    never harsh, and consistent with the dashboard's strong-match threshold."""
    if score >= STRONG_FIT:
        return "strong", "a strong"
    if score >= SOLID_FIT:
        return "solid", "a solid"
    if score >= MODERATE_FIT:
        return "moderate", "a workable"
    return "stretch", "more of a stretch at"


@dataclass
class MatchReason:
    """One human-readable "why this matches" line, derived from the breakdown."""

    label: str              # short headline, e.g. "Strong skill match"
    detail: str = ""        # specifics, e.g. "You have Python, AWS, Kubernetes"
    sentiment: str = "positive"  # positive | neutral | caution


@dataclass
class MatchResult:
    job: JobPosting
    score: float  # 0-100
    breakdown: MatchBreakdown
    matching_skills: list[str] = field(default_factory=list)
    gap_skills: list[str] = field(default_factory=list)
    reasons: list[MatchReason] = field(default_factory=list)  # why it matched (ranked)


def explain_match(
    result: "MatchResult", profile: UserProfile, weights: "MatchWeights"
) -> list[MatchReason]:
    """Turn a scored match into a short, ranked list of plain-language reasons —
    "skill overlap, salary alignment, location and seniority" — so the user can see
    WHY a role is a good fit, not just a number. Deterministic (no LLM): every reason
    comes from a breakdown component, ranked by its weighted contribution to the score.
    Returns the strongest positives first, plus at most one caution."""
    job = result.job
    b = result.breakdown
    w = weights.normalized()
    prefs = profile.preferences
    pos: list[tuple[float, MatchReason]] = []
    cautions: list[MatchReason] = []

    # Skills — the most concrete signal.
    if result.matching_skills:
        names = ", ".join(result.matching_skills[:3])
        more = len(result.matching_skills) - 3
        detail = f"You have {names}" + (f" +{more} more" if more > 0 else "")
        label = "Strong skill match" if b.skills >= 0.6 else "Skill overlap"
        pos.append((b.skills * w.skills, MatchReason(label, detail, "positive")))
    if result.gap_skills and b.skills < 0.8:
        gaps = ", ".join(result.gap_skills[:3])
        cautions.append(MatchReason("A few gaps", f"Not shown on your résumé: {gaps}", "caution"))

    # Semantic — overall background fit.
    if b.semantic >= 0.72:
        pos.append((b.semantic * w.semantic,
                    MatchReason("Fits your background", "Closely matches your résumé and experience", "positive")))

    # Salary.
    if job.salary_range and (job.salary_range.minimum or job.salary_range.maximum):
        if b.salary >= 0.85:
            pos.append((b.salary * w.salary, MatchReason("Pay in your range", job.salary_display, "positive")))
        elif b.salary < 0.5:
            cautions.append(MatchReason("Pay below your target", job.salary_display, "caution"))

    # Location / remote.
    if job.remote and prefs.remote_ok:
        pos.append((b.location * w.location + 1e-3, MatchReason("Remote", "Matches your remote preference", "positive")))
    elif b.location >= 0.9 and job.location:
        pos.append((b.location * w.location, MatchReason("Location match", job.location, "positive")))
    elif b.location <= 0.3 and job.location:
        cautions.append(MatchReason("Location may not fit", job.location, "caution"))

    # Seniority.
    if prefs.seniority:
        if b.seniority >= 0.85:
            pos.append((b.seniority * w.seniority,
                        MatchReason("Right level", f"Matches your {prefs.seniority} target", "positive")))
        elif b.seniority <= 0.5:
            cautions.append(MatchReason("Different level", "Seniority differs from your target", "caution"))

    # Recency.
    if b.recency >= 0.8 and job.posted_ago:
        pos.append((b.recency * w.recency, MatchReason("Fresh posting", f"Posted {job.posted_ago}", "positive")))

    pos.sort(key=lambda t: t[0], reverse=True)
    reasons = [r for _, r in pos][:4]
    if cautions:
        reasons.append(cautions[0])  # at most one caution — keep the card digestible
    return reasons


# --- component scorers ------------------------------------------------------
_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#.\-]{1,}")


#: Generic words that shouldn't, on their own, make a skill "present" in a posting.
_SKILL_STOP = {"and", "the", "for", "with", "of", "in", "to", "a", "an", "management",
               "support", "services", "service", "systems", "system", "team", "skills"}


def _skill_tokens(skill: str) -> set[str]:
    return set(_TOKEN.findall(skill.lower()))


def _skill_present(skill: str, job_text: str) -> bool:
    """A profile skill counts as present when a MAJORITY of its meaningful tokens appear in
    the posting — token-based, not exact-substring, so "IT Management" matches a JD that says
    "manage IT operations" instead of only the literal phrase. The whole phrase matching still
    counts (fast path)."""
    if skill.lower() in job_text:
        return True
    toks = _skill_tokens(skill)
    strong = {t for t in toks if t not in _SKILL_STOP and len(t) > 2}
    probe = strong or toks
    if not probe:
        return False
    hit = sum(1 for t in probe if t in job_text)
    return hit / len(probe) >= 0.6


#: Skills score when it can't be computed from data — a job with no description AND no
#: requirements (a title-and-link-only posting), or a profile with no parsed skills. This is
#: "unknown", NOT "no skills match": returning a hard 0 here (weighted 0.30) tanked otherwise
#: strong matches whose semantic fit is high. A mild neutral lets the now-reliable semantic
#: signal carry the fit, consistent with the unknown-salary (0.6) / unspecified-location (0.7)
#: neutrals. A real 0-overlap when data DOES exist on both sides is still scored as computed.
_SKILLS_UNKNOWN = 0.6

#: A body that is just the title plus an import note, not a real job description. Most
#: inbox/alert-sourced postings arrive title-only with one of these placeholder lines; matching
#: skills against them yields keyword NOISE (a coincidental hit scores 100, a real fit scores 0).
_PLACEHOLDER_DESC = re.compile(
    r"imported from|surfaced from|from a[n]?\b.*\balert|job alert|alert email|only a title",
    re.I,
)


def _has_real_jd(desc: str, reqs: list[str]) -> bool:
    """True only when the posting has enough body to judge skills: real requirements, or a
    description that isn't a short title-plus-import-note placeholder."""
    real_reqs = len(reqs) >= 2  # a lone "requirement" is usually a category/noise tag
    if _PLACEHOLDER_DESC.search(desc):
        return real_reqs           # an import-note body isn't a real JD
    if not reqs and len(desc) < 40:
        return False               # near-empty stub
    return bool(reqs or desc)


def skills_fit(profile: UserProfile, job: JobPosting) -> tuple[float, list[str], list[str]]:
    """Return (score 0-1, matching_skills, gap_skills) via requirement overlap.

    When skills can't be judged — no profile skills, or no real job description/requirements
    (a title-only / placeholder posting) — the score is ``_SKILLS_UNKNOWN`` with no
    matching/gaps, so keyword NOISE on a stub posting can't invert the ranking."""
    reqs = [r.strip() for r in job.requirements if r.strip()]
    desc = (job.description or "").strip()
    profile_skills = profile.skills or []
    # Nothing real to judge on at least one side -> unknown, not a noisy 0 or 100.
    if not profile_skills or not _has_real_jd(desc, reqs):
        return _SKILLS_UNKNOWN, [], []

    job_text = (desc + " " + " ".join(reqs)).lower()
    # Token-based presence (not exact-substring), so an IT résumé matches IT postings that
    # phrase the same skill differently — fixes good matches scoring 0 while a coincidental
    # keyword hit scored another role 100.
    matching = [s for s in profile_skills if _skill_present(s, job_text)]

    # Gap: requirement phrases the profile does not evidence.
    profile_blob = " ".join(profile_skills).lower()
    gaps = [r for r in reqs if not any(tok in profile_blob for tok in _skill_tokens(r))]

    denom = max(len(reqs), 1) if reqs else len(profile_skills)
    covered = len(matching) if not reqs else len(reqs) - len(gaps)
    score = max(0.0, min(1.0, covered / denom))
    return score, matching, gaps


def location_fit(profile: UserProfile, job: JobPosting) -> float:
    prefs = profile.preferences
    if job.remote and prefs.remote_ok:
        return 1.0
    targets = [t.lower() for t in prefs.target_locations]
    if not targets:
        return 0.7 if not job.remote else 0.8  # neutral-ish when unspecified
    loc = job.location.lower()
    if any(t in loc or loc in t for t in targets):
        return 1.0
    return 0.2 if not job.remote else 0.6


#: Fallback salary floor (USD) by seniority rank, used ONLY when the user hasn't set an
#: explicit minimum but their target implies a senior+ level. Conservative US-market
#: heuristic so a director-targeter isn't shown a $30k role as the top match; the moment
#: the user sets their own floor, that wins. Junior/mid ranks get no imposed floor.
_SENIORITY_FLOOR = {3: 95_000, 4: 120_000, 5: 150_000, 6: 160_000}  # senior, lead/staff, principal, director


def _effective_seniority_rank(profile: UserProfile) -> Optional[int]:
    """The user's target seniority rank: the explicit preference when set, otherwise
    inferred from their target roles / headline (e.g. "IT Director" -> director). None
    when nothing implies a level."""
    prefs = profile.preferences
    want = (prefs.seniority or "").lower()
    if want in _SENIORITY_RANK:
        return _SENIORITY_RANK[want]
    text = " ".join([*(prefs.target_roles or []), profile.headline or ""]).lower()
    best: Optional[int] = None
    for level, hints in _SENIORITY_HINTS.items():
        if any(h in text for h in hints):
            rank = _SENIORITY_RANK[level]
            best = rank if best is None else max(best, rank)
    return best


def _effective_salary_floor(profile: UserProfile) -> Optional[int]:
    """The user's pay floor: their explicit minimum when set, else a conservative floor
    derived from their target seniority (so an unset profile targeting a senior+ role
    still filters out far-below-band pay). None when there's nothing to derive from."""
    wr = profile.preferences.salary_range
    if wr and wr.minimum:
        return wr.minimum
    rank = _effective_seniority_rank(profile)
    return _SENIORITY_FLOOR.get(rank) if rank is not None else None


def salary_fit(profile: UserProfile, job: JobPosting) -> float:
    have = job.salary_range
    if not have or (have.minimum is None and have.maximum is None):
        return 0.6  # unknown job pay — mildly neutral
    floor = _effective_salary_floor(profile)
    wr = profile.preferences.salary_range
    want_max = wr.maximum if (wr and wr.maximum) else None
    if floor is None and want_max is None:
        return 0.7  # no target (explicit or derivable) to compare against
    w_min = floor or 0
    w_max = want_max or (w_min * 3 if w_min else 10**9)
    h_min = have.minimum or have.maximum or 0
    h_max = have.maximum or have.minimum or 0
    # Overlap of [w_min,w_max] and [h_min,h_max].
    overlap = max(0, min(w_max, h_max) - max(w_min, h_min))
    span = max(1, w_max - w_min)
    if overlap > 0:
        return min(1.0, 0.6 + 0.4 * overlap / span)
    # No overlap: penalize by distance below the user's floor.
    if h_max < w_min:
        return max(0.0, 0.5 - (w_min - h_max) / max(1, w_min))
    return 0.5


def target_mismatch_factor(profile: UserProfile, job: JobPosting) -> float:
    """A multiplicative demotion in (0, 1] for a posting that clearly sits below the user's
    target — pay well under their (explicit or derived) floor, or a level far below a
    senior+ target. The per-component salary/seniority weights (0.08 / 0.05) are far too
    small on their own to stop a far-below role from topping the list; this gate is what
    keeps, e.g., a $30k remote coordinator from outranking a $150k+ director for a
    director-targeter. Returns 1.0 (no effect) unless a target is known AND clearly missed."""
    factor = 1.0
    # Pay clearly below the floor.
    floor = _effective_salary_floor(profile)
    have = job.salary_range
    if floor and have:
        hi = have.maximum or have.minimum
        if hi and hi < floor:
            shortfall = (floor - hi) / floor  # 0..1, fraction below floor
            if shortfall >= 0.25:  # >25% under the floor — a real, not marginal, miss
                factor *= max(0.55, 1.0 - 0.6 * shortfall)
    # Level far below a senior+ target (e.g. a junior/associate role for a director).
    want_rank = _effective_seniority_rank(profile)
    if want_rank is not None and want_rank >= 3:
        job_rank = _implied_seniority(job)
        if job_rank is not None and (want_rank - job_rank) >= 3:
            factor *= 0.7
    return factor


def _implied_seniority(job: JobPosting) -> Optional[int]:
    # Prefer the structured seniority parsed at ingestion; fall back to the text.
    if job.seniority and job.seniority.lower() in _SENIORITY_RANK:
        return _SENIORITY_RANK[job.seniority.lower()]
    text = (job.title + " " + job.description).lower()
    best: Optional[int] = None
    for level, hints in _SENIORITY_HINTS.items():
        if any(h in text for h in hints):
            rank = _SENIORITY_RANK[level]
            best = rank if best is None else max(best, rank)
    return best


def seniority_fit(profile: UserProfile, job: JobPosting) -> float:
    want_rank = _effective_seniority_rank(profile)  # explicit pref, else derived from target/headline
    if want_rank is None:
        return 0.7
    job_rank = _implied_seniority(job)
    if job_rank is None:
        return 0.7
    diff = abs(want_rank - job_rank)
    return max(0.0, 1.0 - 0.25 * diff)


def recency_fit(job: JobPosting) -> float:
    """Fresher postings score higher; unknown age is neutral (never penalized).
    ~1.0 for the last few days, decaying to ~0.2 by ~90 days old."""
    age = job.age_days
    if age is None:
        return 0.5
    if age <= 3:
        return 1.0
    if age >= 90:
        return 0.15
    return round(1.0 - 0.85 * (age - 3) / 87, 3)


# ---------------------------------------------------------------------------
# A1.1 — Readiness: how prepared the candidate is to COMPETE for this role.
#
# Distinct from Match (how well you fit) and Trust (is it real): readiness reads
# requirement coverage, the number/severity of gaps, and the strength of the
# evidence the user can draw on. It is None — honest uncertainty, not a confident
# number — when the posting has no real description to assess against (title-only).
# ``evidence_strength`` is a 0-1 hook: 0.5 today when the user has a résumé to tailor
# from, later driven by the A2 Evidence Vault's verified-fact strength.
# ---------------------------------------------------------------------------

#: A requirement phrase that reads as HARD (a missing one weighs more in the gap penalty).
_HARD_REQ = re.compile(r"\b(required|require[ds]?|must|minimum|at least|years?)\b", re.I)


def _gap_severity(gap: str) -> float:
    return 1.6 if _HARD_REQ.search(gap or "") else 1.0


@dataclass
class ReadinessResult:
    """How ready the candidate is to compete for THIS role. ``score`` is None when the
    posting is title-only and can't be assessed; every point of the score has a reason."""

    score: Optional[int]  # 0-100, or None when unassessable
    reasons: list[str] = field(default_factory=list)
    coverage: float = 0.0  # 0-1 fraction of listed requirements covered
    assessable: bool = True


def readiness_score(
    result: "MatchResult", job: JobPosting, *, evidence_strength: float = 0.0
) -> ReadinessResult:
    """Readiness 0-100 from requirement coverage − gap penalty + evidence bonus.

    Returns ``score=None`` when the posting has no real description/requirements to judge
    (a title-only placeholder), so the assistant says "open the posting" instead of
    inventing a confident number — consistent with the no-JD fit-brief flow."""
    reqs = [r.strip() for r in (job.requirements or []) if r.strip()]
    desc = (job.description or "").strip()
    if not _has_real_jd(desc, reqs):
        return ReadinessResult(
            score=None,
            assessable=False,
            coverage=0.0,
            reasons=["Open the posting so I can read the real requirements and assess how ready you are"],
        )

    matching = list(result.matching_skills or [])
    gaps = list(result.gap_skills or [])
    if reqs:
        covered = max(0, len(reqs) - len(gaps))
        coverage = covered / len(reqs)
    else:
        # A real description but no structured requirements — lean on the skills signal.
        coverage = max(0.0, min(1.0, result.breakdown.skills))
        covered = round(coverage * max(1, len(reqs) or len(matching) or 1))

    gap_penalty = min(45.0, 8.0 * sum(_gap_severity(g) for g in gaps))
    bonus = 10.0 * max(0.0, min(1.0, evidence_strength))
    score = int(round(max(0.0, min(100.0, 100.0 * coverage - gap_penalty + bonus))))

    reasons: list[str] = []
    if reqs:
        reasons.append(f"Covers {covered} of {len(reqs)} listed requirements")
    if matching:
        names = ", ".join(matching[:3])
        reasons.append("You bring " + names + (f" +{len(matching) - 3} more" if len(matching) > 3 else ""))
    if gaps:
        names = ", ".join(gaps[:3])
        reasons.append("Gaps to close: " + names + (f" +{len(gaps) - 3} more" if len(gaps) > 3 else ""))
    if evidence_strength > 0:
        reasons.append("You have a résumé on file to tailor from")
    return ReadinessResult(score=score, reasons=reasons, coverage=round(coverage, 3), assessable=True)


# ---------------------------------------------------------------------------
# A1.2 — Trust: is the opportunity real? A named score built on the authenticity
# signal (scam / urgency / vague / implausible-pay / domain, already encoded there)
# plus provenance signals the authenticity engine doesn't cover: cross-board
# duplication, staleness, and an unreachable source page. Reported WITH the signals
# that fired and a confidence (how much we could actually check) — never as certainty.
# ---------------------------------------------------------------------------

#: Human labels for the authenticity flags when surfaced as trust signals.
_TRUST_FLAG_LABELS = {
    "known_scam_source": "Flagged as a known scam source",
    "young_domain": "Company domain is very new",
    "unverified_company": "No verifiable company domain",
    "high_posting_velocity": "Source is posting an unusual number of roles",
    "implausible_salary": "Pay looks implausible for the role",
    "urgency_language": "Uses high-pressure urgency language",
    "vague_requirements": "Requirements are unusually vague",
    "excessive_promises": "Makes exaggerated income promises",
    "contact_off_platform": "Pushes contact off-platform",
}

#: A posting older than this (days) is treated as possibly stale/already-filled.
_TRUST_STALE_DAYS = 45


@dataclass
class TrustResult:
    """Whether an opportunity is real, as a 0-100 score plus the signals that fired and a
    confidence in [0,1] (how much could actually be checked). Never shown as certainty."""

    score: int
    signals: list[str] = field(default_factory=list)  # human-readable, for the user
    flags: list[str] = field(default_factory=list)  # machine keys, for logic/tests
    confidence: float = 0.0


def trust_score(
    job: JobPosting,
    verification: Optional[VerificationResult] = None,
    *,
    stale_days: int = _TRUST_STALE_DAYS,
) -> TrustResult:
    """Trust 0-100 for a posting. Starts from the authenticity score (or 100 when none is
    available yet) and subtracts provenance penalties, surfacing each as a named signal."""
    score = int(verification.authenticity_score) if verification is not None else 100
    signals: list[str] = []
    flags: list[str] = []

    for f in getattr(verification, "flags", None) or []:
        key = getattr(f, "value", str(f))
        flags.append(key)
        signals.append(_TRUST_FLAG_LABELS.get(key, key.replace("_", " ")))

    # Cross-board duplication — the same opening re-posted elsewhere. Mild: common and
    # often legitimate, but worth noting so a "seen it everywhere" posting reads honestly.
    if job.cross_posting_ids:
        score -= 8
        flags.append("cross_posting")
        signals.append("Also appears on other boards (same opening cross-posted)")

    # Staleness — an old posting may already be filled. Heuristic in v1 (a real re-check
    # of the source is Phase B); scales mildly with age past the threshold.
    age = job.age_days
    if age is not None and age >= stale_days:
        score -= min(20, 5 + ((age - stale_days) // 15) * 5)
        flags.append("stale")
        signals.append(f"Posted {age} days ago — may already be filled")

    # Source page couldn't be reached to confirm the posting is live (JD fetch parked).
    if getattr(job, "jd_blocked", False):
        score -= 6
        flags.append("source_unreachable")
        signals.append("The source page couldn't be reached to confirm it's still live")

    # Tier-2 live re-check found the posting gone — not an actionable opportunity anymore.
    # A strong penalty (distinct from authenticity: a legit role can still be filled).
    if getattr(verification, "still_open", None) is False:
        score -= 60
        flags.append("closed")
        signals.append("A live re-check found this posting is no longer open")

    score = max(0, min(100, score))

    # Confidence: how many independent facts we could actually check. Low confidence means
    # "we don't have much to go on", NOT "it's fine" — surfaced alongside the score.
    known = sum((
        bool((job.company_domain or "").strip()),
        bool((job.url or "").startswith("http")),
        age is not None,
        job.salary_range is not None,
    ))
    return TrustResult(score=score, signals=signals, flags=flags, confidence=round(known / 4.0, 2))


# ---------------------------------------------------------------------------
# Tier-1 freshness / legitimacy stamp — "is this real and still open?", derived from
# the data we already have (authenticity check time + posting age + trust flags). The
# live still-open re-check (which can add `verified_open` / `closed`) is Tier 2 (B1.1).
# ---------------------------------------------------------------------------

def _ago(when: datetime, now: Optional[datetime] = None) -> str:
    """Compact relative time for a check timestamp — 'just now', '20m ago', '3h ago',
    'yesterday', '4 days ago'. Hour-granular (unlike the day-granular ``posted_ago``)."""
    now = now or utcnow()
    if when.tzinfo is None:
        now = now.replace(tzinfo=None)
    secs = max(0, (now - when).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    days = int(secs // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


@dataclass
class FreshnessSignal:
    """Tier-1 stamp. ``state`` ∈ {verified_recent, aging, unconfirmed, flagged}; ``label``
    is ready-to-show copy; ``checked_at`` is the last authenticity check (None if never)."""

    state: str
    label: str
    checked_at: Optional[datetime] = None


def freshness_signal(
    job: JobPosting,
    verification: Optional[VerificationResult] = None,
    *,
    stale_days: int = _TRUST_STALE_DAYS,
    now: Optional[datetime] = None,
) -> FreshnessSignal:
    """Honest Tier-1 freshness from existing data only — never claims 'open' without a live
    check (that's Tier 2). Priority: flagged → unconfirmed → aging → verified_recent."""
    now = now or utcnow()
    checked_at = getattr(verification, "checked_at", None)
    auth = int(verification.authenticity_score) if verification is not None else None
    still_open = getattr(verification, "still_open", None)
    live_at = getattr(verification, "last_live_check_at", None)

    # Flagged — the authenticity policy hides it, or the score is in the flagged band.
    if verification is not None and (verification.display_action == "hidden" or (auth is not None and auth <= 39)):
        return FreshnessSignal("flagged", "Flagged — review before applying", checked_at)

    # Closed — a Tier-2 live re-check confirmed the posting is gone.
    if still_open is False:
        return FreshnessSignal("closed", "Looks closed — no longer accepting", live_at or checked_at)

    # Unconfirmed — the source couldn't be reached, or we have no authenticity check yet.
    if getattr(job, "jd_blocked", False):
        return FreshnessSignal("unconfirmed", "Couldn't confirm it's still live", checked_at)
    if verification is None or checked_at is None:
        return FreshnessSignal("unconfirmed", "Not verified yet", None)

    # Verified-open — a Tier-2 live re-check confirmed it's still reachable/open. Beats aging.
    if still_open is True:
        stamp = _ago(live_at, now) if live_at else "recently"
        return FreshnessSignal("verified_open", f"Verified open · checked {stamp}", live_at or checked_at)

    # Aging — old enough it may already be filled (heuristic; the live closure check is Tier 2).
    age = job.age_days
    if age is not None and age >= stale_days:
        return FreshnessSignal("aging", f"Posted {age} days ago — may be filled", checked_at)

    # Verified-recent — authenticity checked and the posting isn't aging/flagged.
    return FreshnessSignal("verified_recent", f"Checked {_ago(checked_at, now)}", checked_at)


# ---------------------------------------------------------------------------
# A1.3 — The single recommendation: one call on top of the three scores.
#
# Match (fit), Readiness (prepared), Trust (real) stay separate numbers; this
# collapses them into a decision — apply | prep | skip | verify — with a reason
# that names the dimension that decided it. Trust gates everything: a great fit
# on a low-trust posting resolves to VERIFY, not apply ("worth my time and data").
# When readiness is None (no JD read yet), the call leans on Match + Trust and the
# reason says the requirements aren't visible — never a confident "apply" on a stub.
# ---------------------------------------------------------------------------

#: Below this trust, confirm the posting is real before anything else.
_TRUST_FLOOR = 40
#: Match thresholds the recommendation keys off.
_REC_STRONG_MATCH = 75
_REC_SOLID_MATCH = 60
_REC_WEAK_MATCH = 45
#: Readiness thresholds.
_REC_READY_OK = 70
_REC_READY_LOW = 60


@dataclass
class RecommendationResult:
    """The single call on top of the three scores. ``action`` is one of
    apply | prep | skip | verify; ``reason`` names the deciding dimension."""

    action: str  # apply | prep | skip | verify
    reason: str = ""


def recommend(
    match: float,
    readiness: Optional[int],
    trust: int,
    *,
    trust_confidence: Optional[float] = None,
) -> RecommendationResult:
    """Collapse Match / Readiness / Trust into one decision + a one-line reason.

    Trust gates everything (low trust → ``verify`` regardless of fit). With a readable
    JD, the mapping is: strong fit + ready → ``apply``; strong fit + gaps → ``prep``;
    weak fit → ``skip``; otherwise ``prep`` when readiness trails fit, else ``apply``.
    ``readiness is None`` (title-only posting) leans on Match + Trust and says so."""
    m = int(round(match))
    t = int(round(trust))
    r = None if readiness is None else int(round(readiness))

    # Trust gate — a low-trust posting must be confirmed real before investing time,
    # no matter how strong the fit looks.
    if t < _TRUST_FLOOR:
        low_conf = trust_confidence is not None and trust_confidence < 0.5
        tail = " and little could be checked" if low_conf else ""
        return RecommendationResult(
            "verify",
            f"Trust is low ({t}/100){tail} — confirm it's a real posting before spending time on it",
        )

    # No JD to read → can't assess readiness. Lean on Match + Trust, and say the
    # requirements aren't visible yet rather than invent a confident call.
    if r is None:
        if m < _REC_WEAK_MATCH:
            return RecommendationResult(
                "skip", f"Fit looks weak ({m}/100) and there's no job description to change that"
            )
        if m >= _REC_STRONG_MATCH:
            return RecommendationResult(
                "apply",
                f"Strong surface fit ({m}/100) and trusted — open the posting to confirm you're ready",
            )
        return RecommendationResult(
            "prep",
            f"Looks like a fit ({m}/100), but I can't read the requirements yet — open the posting to assess readiness",
        )

    # Full picture: Match + Readiness both known, Trust clears the floor.
    if m >= _REC_STRONG_MATCH and r >= _REC_READY_OK:
        return RecommendationResult("apply", f"Strong fit ({m}) and you're ready ({r}) — go for it")
    if m >= _REC_SOLID_MATCH and r < _REC_READY_LOW:
        return RecommendationResult(
            "prep", f"Strong fit ({m}), but readiness is {r} — close the gaps first, then apply"
        )
    if m < _REC_WEAK_MATCH:
        return RecommendationResult("skip", f"Fit is low ({m}) — skip unless you want a stretch")
    if r < m:
        return RecommendationResult(
            "prep", f"Readiness ({r}) trails the fit ({m}) — a little prep before you apply"
        )
    return RecommendationResult("apply", f"You're ready ({r}) for a solid fit ({m}) — apply")

"""Target-aware ranking: derive a salary floor / seniority target from the user's stated
role when the explicit preferences are empty, and demote postings that clearly sit below
that target — so a $30k remote coordinator can't outrank a $150k+ IT Director for a
director-targeter (the bug these guards fix)."""

from __future__ import annotations

from jobsearch.engines.matching.engine import MatchingEngine
from jobsearch.engines.matching.scoring import (
    _effective_salary_floor,
    _effective_seniority_rank,
    salary_fit,
    seniority_fit,
    target_mismatch_factor,
)
from jobsearch.models import JobPosting, UserProfile
from jobsearch.models.user import JobPreferences, SalaryRange

_SENIORITY_DIRECTOR = 6


def _director_profile(**pref_kw) -> UserProfile:
    """A user targeting an IT Director role with NO explicit salary floor or seniority set —
    exactly the account whose matches put a $30k coordinator on top."""
    return UserProfile(
        user_id="u1",
        headline="IT Director",
        preferences=JobPreferences(target_roles=["IT Director"], **pref_kw),
    )


def _travel_job() -> JobPosting:
    return JobPosting(
        title="Remote Travel Coordination Consultant",
        company="Traveling with Michaila",
        remote=True,
        salary_range=SalaryRange(minimum=30_000, maximum=50_000),
    )


def _director_job() -> JobPosting:
    return JobPosting(
        title="Director, IT (Buying Office Client Services & Infrastructure)",
        company="Ross Stores",
        remote=False,
        seniority="director",
        salary_range=SalaryRange(minimum=137_000, maximum=259_000),
    )


# --- derivation --------------------------------------------------------------
def test_seniority_and_floor_derived_from_target_when_unset():
    p = _director_profile()
    assert _effective_seniority_rank(p) == _SENIORITY_DIRECTOR
    assert _effective_salary_floor(p) == 160_000


def test_explicit_preferences_override_derivation():
    p = _director_profile(seniority="mid", salary_range=SalaryRange(minimum=90_000))
    assert _effective_seniority_rank(p) == 2  # explicit "mid" wins over the "IT Director" text
    assert _effective_salary_floor(p) == 90_000  # explicit floor wins over the heuristic


def test_bare_profile_has_no_target_and_is_not_demoted():
    """No prefs, no target role, no headline → salary/seniority stay neutral and nothing
    is demoted (the guards only fire when a target is actually known)."""
    p = UserProfile(user_id="u2")
    assert _effective_seniority_rank(p) is None
    assert _effective_salary_floor(p) is None
    assert salary_fit(p, _travel_job()) == 0.7  # job pay known, but no target to compare to
    assert seniority_fit(p, _director_job()) == 0.7
    assert target_mismatch_factor(p, _travel_job()) == 1.0


# --- the fit components now discriminate -------------------------------------
def test_salary_and_seniority_fit_now_separate_the_two_roles():
    p = _director_profile()
    # Pay: the $30-50k role scores near zero against a derived $160k floor; the director
    # role (which overlaps the floor) scores well. Before the fix both returned a flat 0.7.
    assert salary_fit(p, _travel_job()) < 0.1
    assert salary_fit(p, _director_job()) > 0.6
    # Level: a director-targeted search rates the director role a perfect level match.
    assert seniority_fit(p, _director_job()) == 1.0


# --- the demotion gate + end-to-end ranking ----------------------------------
def test_below_band_role_is_demoted_but_in_band_role_is_not():
    p = _director_profile()
    assert target_mismatch_factor(p, _travel_job()) < 1.0   # far below the floor → demoted
    assert target_mismatch_factor(p, _director_job()) == 1.0  # in band → untouched


def test_director_outranks_far_below_coordinator():
    """The regression: with semantic held equal, the $137-259k IT Director must rank above
    the $30-50k remote coordinator for a director-targeter."""
    p = _director_profile()
    eng = MatchingEngine()
    travel = eng.score(p, _travel_job(), semantic_override=0.5)
    director = eng.score(p, _director_job(), semantic_override=0.5)
    assert director.score > travel.score

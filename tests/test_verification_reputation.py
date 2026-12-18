"""Phase-2 spike: free "good place to work" positive signals (GPTW/Fortune seed + Google proxy).

The free recognition lookup is a pure in-memory seed match (no network). The Google-rating
proxy injects a fake transport so nothing touches the wire.
"""

from __future__ import annotations

import json

from jobsearch.engines.verification import (
    check_company_reputation,
    get_or_check_reputation,
    google_place_rating,
    recognitions_for,
)
from jobsearch.store import InMemoryRepository
from jobsearch.models.company import CompanyProfile


def _places_transport(rating: float, count: int):
    def fetch(url, timeout):
        if "findplacefromtext" in url:
            return (200, json.dumps({"candidates": [{"place_id": "pid-1"}]}))
        if "details" in url:
            return (200, json.dumps({"result": {"rating": rating, "user_ratings_total": count}}))
        return (404, "")
    return fetch


# --- free recognition seed --------------------------------------------------

def test_seed_recognition_match_is_case_and_suffix_insensitive():
    assert recognitions_for("Cisco")[0].kind == "fortune_best"
    assert recognitions_for("cisco inc")             # slug collapses suffix → still matches
    assert recognitions_for("HubSpot")[0].kind == "gptw_certified"


def test_unknown_company_has_no_recognition_not_a_negative():
    assert recognitions_for("Totally Unknown Widgets LLC") == []
    rep = check_company_reputation("Totally Unknown Widgets LLC")
    assert rep.badge is None            # absence = "not found", never a negative badge


def test_recognition_drives_great_place_badge():
    rep = check_company_reputation("Salesforce")
    assert rep.on_best_list and rep.badge["kind"] == "great_place"
    assert rep.badge["confidence"] == "verified"
    assert rep.badge["source"].startswith("https://")


# --- Google rating proxy (optional, keyed) ----------------------------------

def test_no_places_key_skips_rating():
    rep = check_company_reputation("Cisco", places_key="", fetch=_places_transport(4.6, 500))
    assert rep.rating.rating is None    # free badge still present from the seed
    assert rep.badge["kind"] == "great_place"


def test_rating_proxy_only_badges_a_strong_rating():
    strong = google_place_rating("Some Diner", places_key="k", fetch=_places_transport(4.5, 300))
    assert strong.rating == 4.5 and strong.count == 300
    # a strong rating on a NON-recognized company earns the low-confidence proxy badge
    rep = check_company_reputation("Some Diner Co", places_key="k",
                                   fetch=_places_transport(4.5, 300))
    assert rep.badge["kind"] == "well_rated" and rep.badge["confidence"] == "proxy"
    # a weak / thin rating earns no badge
    weak = check_company_reputation("Another Diner", places_key="k",
                                    fetch=_places_transport(3.2, 5))
    assert weak.badge is None


# --- A5 cache ---------------------------------------------------------------

def test_reputation_cached_on_company_profile():
    repo = InMemoryRepository()
    calls = {"n": 0}

    def counting(url, timeout):
        calls["n"] += 1
        return _places_transport(4.7, 400)(url, timeout)

    first = get_or_check_reputation(repo, "Cisco", places_key="k", fetch=counting, day="2026-12-17")
    assert first.on_best_list
    n1 = calls["n"]
    second = get_or_check_reputation(repo, "Cisco", places_key="k", fetch=counting, day="2026-12-17")
    assert second.on_best_list
    assert calls["n"] == n1              # served from the A5 cache, no new Google calls
    profiles = [p for p in repo.all() if isinstance(p, CompanyProfile)]
    assert len(profiles) == 1 and profiles[0].snapshot["reputation"]["on_best_list"] is True


# --- trust_block wiring (matches-card badge, no network) --------------------

def _rep_state(on: bool):
    from jobsearch.api.state import AppState
    from jobsearch.config import Settings
    from jobsearch.engines.integration import MockTokenExchanger
    return AppState(
        settings=Settings(llm_provider="mock", embedding_provider="mock",
                          reputation_checks_enabled=on),
        exchanger=MockTokenExchanger())


def test_trust_block_carries_free_badge_only_when_enabled():
    from jobsearch.api.routers.jobs import trust_block
    from jobsearch.models import JobPosting

    job = JobPosting(title="Engineer", company="Cisco", url="https://x")
    off = trust_block(_rep_state(False), job)
    assert "reputation" not in off
    on = trust_block(_rep_state(True), job)
    assert on["reputation"]["kind"] == "great_place"


def test_trust_block_no_badge_for_unrecognized_company():
    from jobsearch.api.routers.jobs import trust_block
    from jobsearch.models import JobPosting

    job = JobPosting(title="Engineer", company="Nobody Startup LLC", url="https://x")
    block = trust_block(_rep_state(True), job)
    assert "reputation" not in block


# --- consolidated Protect object (the UI badge contract) --------------------

def test_protect_block_assembles_legitimacy_reputation_and_authenticity():
    from jobsearch.api.routers.jobs import _protect_block
    from jobsearch.models import VerificationResult
    from jobsearch.models.job import VerificationFlag

    v = VerificationResult(
        job_posting_id="job_1", authenticity_score=92,
        flags=[VerificationFlag.YOUNG_DOMAIN],
        details={"registry": {"confirmed_entity": True, "is_public_filer": True,
                              "domain_age_days": 4000,
                              "sec": {"ticker": "AAPL"}, "entity": {"confirmed": True},
                              "sources": [{"label": "SEC EDGAR", "url": "https://sec.gov/x"}]}})
    rep_badge = {"kind": "great_place", "confidence": "verified", "label": "Recognized"}
    p = _protect_block(v, rep_badge)
    assert p["legitimacy"]["verified"] is True and p["legitimacy"]["ticker"] == "AAPL"
    assert p["legitimacy"]["sources"][0]["label"] == "SEC EDGAR"
    assert p["reputation"]["kind"] == "great_place"
    assert p["authenticity"] == {"score": 92, "action": "show", "concerns": ["young_domain"]}


def test_matchout_schema_round_trips_protect_and_reputation():
    """Regression: the matches response schema must CARRY protect/reputation — they were being
    silently dropped because the fields weren't declared on MatchOut."""
    from jobsearch.api.schemas import MatchOut

    tb = {"trust": 80, "protect": {"authenticity": {"score": 90, "action": "show", "concerns": []}},
          "reputation": {"kind": "great_place"}}
    m = MatchOut(job_id="j1", title="T", company="Cisco", score=70.0,
                 matching_skills=[], gap_skills=[], **tb)
    dumped = m.model_dump()
    assert dumped["protect"]["authenticity"]["action"] == "show"
    assert dumped["reputation"]["kind"] == "great_place"


def test_protect_block_omits_absent_parts():
    from jobsearch.api.routers.jobs import _protect_block
    from jobsearch.models import VerificationResult

    # verification present but no registry enrichment, no reputation → only authenticity
    v = VerificationResult(job_posting_id="job_2", authenticity_score=80, details={})
    p = _protect_block(v, None)
    assert set(p.keys()) == {"authenticity"}
    # nothing at all → empty (trust_block then omits the key)
    assert _protect_block(None, None) == {}

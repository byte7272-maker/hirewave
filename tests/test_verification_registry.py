"""Phase-1 spike: registry-checked company legitimacy (SEC EDGAR + GLEIF + RDAP).

Every test injects a fake transport (``(url, timeout) -> (status, body)``) so nothing touches
the wire — the same convention the live clients use, just with canned responses.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from jobsearch.engines.verification import (
    VerificationContext,
    VerificationEngine,
    check_company_registry,
    clear_sec_cache,
    domain_age,
    get_or_check_registry,
    gleif_lei_lookup,
    sec_edgar_lookup,
)
from jobsearch.engines.verification import registry as _registry
from jobsearch.models.job import VerificationFlag
from jobsearch.store import InMemoryRepository
from jobsearch.models.company import CompanyProfile

NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)

# --- canned registry payloads ----------------------------------------------

_SEC_TICKERS = json.dumps({
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 79958, "ticker": "ROST", "title": "ROSS STORES INC"},
})

_GLEIF_ACTIVE = json.dumps({"data": [{
    "id": "HWUPKR0MPOU8FGXBT394",
    "attributes": {"entity": {
        "legalName": {"name": "Apple Inc."},
        "status": "ACTIVE",
        "jurisdiction": "US-CA",
    }},
}]})

_GLEIF_EMPTY = json.dumps({"data": []})

_RDAP_OLD = json.dumps({"events": [
    {"eventAction": "registration", "eventDate": "1987-02-19T05:00:00Z"},
    {"eventAction": "last changed", "eventDate": "2024-01-01T00:00:00Z"},
]})

_RDAP_YOUNG = json.dumps({"events": [
    {"eventAction": "registration", "eventDate": "2026-11-01T00:00:00Z"},
]})


def _transport(routes: dict[str, tuple[int, str]]):
    """A fake Fetcher: match a url by substring to a (status, body) pair; 404 otherwise."""
    def fetch(url: str, timeout: float) -> tuple[int, str]:
        for needle, resp in routes.items():
            if needle in url:
                return resp
        return (404, "")
    return fetch


# --- individual clients -----------------------------------------------------

def test_sec_exact_and_subset_match():
    fetch = _transport({"company_tickers.json": (200, _SEC_TICKERS)})
    exact = sec_edgar_lookup("Apple Inc.", fetch=fetch)
    assert exact.is_filer and exact.ticker == "AAPL" and exact.cik == "0000320193"
    subset = sec_edgar_lookup("Ross Stores", fetch=fetch)
    assert subset.is_filer and subset.ticker == "ROST"


def test_sec_no_false_match_on_generic_token():
    fetch = _transport({"company_tickers.json": (200, _SEC_TICKERS)})
    # "IT" is a single short token — must not latch onto an unrelated registrant.
    assert sec_edgar_lookup("IT", fetch=fetch).is_filer is False
    assert sec_edgar_lookup("Nonexistent Widgets", fetch=fetch).is_filer is False


def test_gleif_active_entity_confirmed():
    fetch = _transport({"api.gleif.org": (200, _GLEIF_ACTIVE)})
    ent = gleif_lei_lookup("Apple Inc.", fetch=fetch)
    assert ent.confirmed and ent.status == "ACTIVE"
    assert ent.lei == "HWUPKR0MPOU8FGXBT394" and ent.jurisdiction == "US-CA"


def test_gleif_empty_not_confirmed():
    fetch = _transport({"api.gleif.org": (200, _GLEIF_EMPTY)})
    assert gleif_lei_lookup("Totally Fake Co", fetch=fetch).confirmed is False


def test_domain_age_old_and_young():
    old = domain_age("apple.com", fetch=_transport({"rdap": (200, _RDAP_OLD)}), now=NOW)
    assert old.days is not None and old.days > 365 * 30
    young = domain_age("scammy.biz", fetch=_transport({"rdap": (200, _RDAP_YOUNG)}), now=NOW)
    assert young.days is not None and young.days < 90


def test_outage_reads_as_unknown_never_bad():
    down = _transport({})  # everything 404s
    rep = check_company_registry("Apple Inc.", "apple.com", fetch=down, now=NOW)
    assert rep.confirmed_entity is False
    assert rep.domain_age.days is None
    assert rep.sources == []


# --- SEC bulk-file cache ----------------------------------------------------

def _counting_fetch(routes):
    counts: dict[str, int] = {}

    def fetch(url, timeout):
        for needle, resp in routes.items():
            if needle in url:
                counts[needle] = counts.get(needle, 0) + 1
                return resp
        return (404, "")
    return fetch, counts


def test_sec_tickers_fetched_once_across_companies():
    clear_sec_cache()
    fetch, counts = _counting_fetch({"company_tickers.json": (200, _SEC_TICKERS)})
    a = sec_edgar_lookup("Apple Inc.", fetch=fetch)
    b = sec_edgar_lookup("Ross Stores", fetch=fetch)
    assert a.ticker == "AAPL" and b.ticker == "ROST"
    assert counts["company_tickers.json"] == 1  # bulk file pulled once, reused for both


def test_sec_cache_refetches_after_ttl():
    clear_sec_cache()
    fetch, counts = _counting_fetch({"company_tickers.json": (200, _SEC_TICKERS)})
    assert _registry._load_sec_tickers(fetch, ttl=0.0) is not None  # ttl=0 → always expired
    assert _registry._load_sec_tickers(fetch, ttl=0.0) is not None
    assert counts["company_tickers.json"] == 2


def test_sec_cache_serves_stale_map_when_fetch_fails():
    clear_sec_cache()
    good, _ = _counting_fetch({"company_tickers.json": (200, _SEC_TICKERS)})
    _registry._load_sec_tickers(good)              # prime the cache
    down = _transport({})                           # now every fetch 404s
    assert sec_edgar_lookup("Apple Inc.", fetch=down).ticker == "AAPL"  # stale map still matches


# --- coordinator ------------------------------------------------------------

def test_check_company_registry_combines_and_sources():
    fetch = _transport({
        "company_tickers.json": (200, _SEC_TICKERS),
        "api.gleif.org": (200, _GLEIF_ACTIVE),
        "rdap": (200, _RDAP_OLD),
    })
    rep = check_company_registry("Apple Inc.", "apple.com", fetch=fetch, now=NOW)
    assert rep.confirmed_entity and rep.is_public_filer
    labels = {s["label"] for s in rep.sources}
    assert labels == {"SEC EDGAR", "GLEIF LEI", "Domain (RDAP)"}
    d = rep.to_dict()
    assert d["is_public_filer"] and d["sec"]["ticker"] == "AAPL"


# --- Trust-engine wiring ----------------------------------------------------

def test_registry_confirmation_clears_unverified_flag(scam_job):
    """A domain-less posting from an off-platform board normally earns UNVERIFIED_COMPANY;
    a registry-confirmed entity clears it and records the positive facts."""
    scam_job.description = "Standard analyst role at our firm."  # strip the scam language
    engine = VerificationEngine()

    plain = engine.verify(scam_job, context=VerificationContext())
    assert VerificationFlag.UNVERIFIED_COMPANY in plain.flags

    fetch = _transport({
        "company_tickers.json": (200, _SEC_TICKERS),
        "api.gleif.org": (200, _GLEIF_ACTIVE),
    })
    rep = check_company_registry("Apple Inc.", "", fetch=fetch, now=NOW)
    ctx = VerificationContext.from_registry(rep)
    confirmed = engine.verify(scam_job, context=ctx)
    assert VerificationFlag.UNVERIFIED_COMPANY not in confirmed.flags
    assert confirmed.authenticity_score >= plain.authenticity_score
    assert confirmed.details["registry"]["is_public_filer"] is True


def test_from_registry_feeds_young_domain(matching_job):
    """A registry-resolved young domain drives the real YOUNG_DOMAIN flag."""
    rep = check_company_registry(
        "Globex", "globex.com",
        fetch=_transport({"rdap": (200, _RDAP_YOUNG)}), now=NOW,
    )
    ctx = VerificationContext.from_registry(rep)
    result = VerificationEngine().verify(matching_job, context=ctx)
    assert VerificationFlag.YOUNG_DOMAIN in result.flags


# --- A5 cache ---------------------------------------------------------------

def test_registry_cached_on_company_profile_once_per_day():
    repo = InMemoryRepository()
    calls = {"n": 0}

    def counting(url: str, timeout: float) -> tuple[int, str]:
        calls["n"] += 1
        if "company_tickers.json" in url:
            return (200, _SEC_TICKERS)
        if "api.gleif.org" in url:
            return (200, _GLEIF_ACTIVE)
        return (404, "")

    first = get_or_check_registry(repo, "Apple Inc.", "", fetch=counting, now=NOW, day="2026-12-16")
    assert first.is_public_filer
    hits_after_first = calls["n"]
    assert hits_after_first > 0

    second = get_or_check_registry(repo, "Apple Inc.", "", fetch=counting, now=NOW, day="2026-12-16")
    assert second.is_public_filer
    assert calls["n"] == hits_after_first  # served from the A5 cache, no new fetches

    profiles = [p for p in repo.all() if isinstance(p, CompanyProfile)]
    assert len(profiles) == 1
    assert profiles[0].snapshot["registry"]["sec"]["ticker"] == "AAPL"


# --- gated + lazy verification wiring (AppState.verify_job) ------------------

def _state(*, registry_on: bool):
    from jobsearch.api.state import AppState
    from jobsearch.config import Settings
    from jobsearch.engines.integration import MockTokenExchanger

    return AppState(
        settings=Settings(llm_provider="mock", embedding_provider="mock",
                          registry_checks_enabled=registry_on),
        exchanger=MockTokenExchanger(),
    )


def _domainless_job(state):
    from jobsearch.models import JobPosting
    return state.jobs.add(JobPosting(
        source_platform="unknown_board", title="Analyst", company="Apple Inc.",
        company_domain="", description="Standard analyst role at our firm.",
        url="https://x/job"))


def test_verify_job_gate_off_does_not_touch_registry():
    state = _state(registry_on=False)
    job = _domainless_job(state)
    v = state.verify_job(job, enrich=True)          # enrich requested but gate off
    assert "registry" not in (v.details or {})
    assert VerificationFlag.UNVERIFIED_COMPANY in v.flags


def test_verify_job_gate_on_enriches_from_a5_cache():
    state = _state(registry_on=True)
    job = _domainless_job(state)
    # seed the A5 cache so the lazy lookup serves from cache (no network)
    get_or_check_registry(
        state.companies, "Apple Inc.", "",
        fetch=_transport({"company_tickers.json": (200, _SEC_TICKERS),
                          "api.gleif.org": (200, _GLEIF_ACTIVE)}), now=NOW)

    v = state.verify_job(job, enrich=True)
    assert v.details["registry"]["is_public_filer"] is True
    assert VerificationFlag.UNVERIFIED_COMPANY not in v.flags


def test_verify_job_enrich_false_stays_cache_only():
    """List/visibility callers (enrich=False) never fan out to the registries."""
    state = _state(registry_on=True)
    job = _domainless_job(state)
    v = state.verify_job(job, enrich=False)
    assert "registry" not in (v.details or {})
    assert VerificationFlag.UNVERIFIED_COMPANY in v.flags


def test_verify_job_upgrades_a_plain_cached_result_on_first_enriched_view():
    state = _state(registry_on=True)
    job = _domainless_job(state)
    plain = state.verify_job(job, enrich=False)     # caches a plain result first
    assert "registry" not in (plain.details or {})
    get_or_check_registry(
        state.companies, "Apple Inc.", "",
        fetch=_transport({"company_tickers.json": (200, _SEC_TICKERS),
                          "api.gleif.org": (200, _GLEIF_ACTIVE)}), now=NOW)
    enriched = state.verify_job(job, enrich=True)   # same job, now viewed with enrichment
    assert enriched.details["registry"]["is_public_filer"] is True

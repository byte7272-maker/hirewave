"""A5.3 — the Company Intelligence API: cached profile served instantly, a live build gated
on web-research consent, resolve-from-focused-match, and the conversational recital."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.engines.research import build_profile, store_profile
from jobsearch.models import JobPosting

_SRC = [
    {"url": "https://tc.example/acme-raises", "title": "TechCrunch",
     "text": ("Acme Corp, headquartered in Austin, raised $50 million in a Series B round and "
              "is hiring across engineering. Acme launched a new analytics platform.")},
]


def _client():
    state = AppState(settings=Settings(llm_provider="mock", embedding_provider="mock"),
                     exchanger=MockTokenExchanger())
    return TestClient(create_app(state=state)), state


def _register(c, email="a@demo.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "T"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_cache_hit_is_served_instantly_without_consent():
    c, state = _client()
    h = _register(c)
    # pre-seed the cache (as a prior build would have); web_research is NOT granted
    store_profile(state.companies, build_profile("Acme Corp", sources=_SRC))
    out = c.get("/api/v1/companies/Acme Corp/profile", headers=h).json()
    assert out["cached"] is True and out["needs_permission"] is False
    assert out["profile"]["slug"] == "acme"
    assert out["profile"]["news"] and out["profile"]["news"][0]["url"].startswith("https://")
    # the recital leads with the overview + offers links on demand (not dumped)
    assert "Acme" in out["reply"]
    assert out["offer"]["options"] == ["sources", "more news", "full profile"]


def test_live_build_soft_gates_without_web_research():
    c, _ = _client()
    h = _register(c)
    out = c.get("/api/v1/companies/Nonesuch Inc/profile", headers=h).json()
    assert out["needs_permission"] is True and out["scope"] == "web_research"
    assert out["profile"] is None and out["links"]        # quick links so it's not a dead end


def test_resolves_company_from_a_focused_match():
    c, state = _client()
    h = _register(c)
    job = state.jobs.add(JobPosting(title="SRE", company="Globex", url="https://x"))
    out = c.get(f"/api/v1/companies/_/profile?job_id={job.id}", headers=h).json()
    # resolved the name from the job even though the live build is gated
    assert out["company"] == "Globex"


def test_depth_quick_vs_deep_are_cached_separately():
    c, state = _client()
    h = _register(c)
    store_profile(state.companies, build_profile("Acme Corp", depth="quick", sources=_SRC))
    # quick is cached; deep is not, so deep soft-gates (a quick entry can't satisfy deep)
    assert c.get("/api/v1/companies/Acme Corp/profile?depth=quick", headers=h).json()["cached"] is True
    assert c.get("/api/v1/companies/Acme Corp/profile?depth=deep", headers=h).json()["needs_permission"] is True


def test_requires_auth():
    c, _ = _client()
    assert c.get("/api/v1/companies/Acme/profile").status_code in (401, 403)


def test_registry_endpoint_serves_cached_facts():
    """Phase-1 registry read: a pre-seeded A5 cache entry is served without any network."""
    c, state = _client()
    h = _register(c)
    # seed the cache with a fake transport (no wire), as a prior registry check would have
    import json as _json
    from jobsearch.engines.verification.registry import get_or_check_registry

    def fetch(url, timeout):
        if "company_tickers.json" in url:
            return (200, _json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}))
        return (404, "")

    get_or_check_registry(state.companies, "Apple Inc.", "", fetch=fetch)
    out = c.get("/api/v1/companies/Apple Inc./registry", headers=h).json()
    assert out["is_public_filer"] is True and out["confirmed_entity"] is True
    assert out["registry"]["sec"]["ticker"] == "AAPL"


def test_reputation_endpoint_gated_off_by_default():
    c, _ = _client()
    h = _register(c)
    assert c.get("/api/v1/companies/Cisco/reputation", headers=h).status_code == 404


def test_reputation_endpoint_serves_free_recognition_badge():
    from jobsearch.config import Settings
    from jobsearch.api.state import AppState
    from jobsearch.engines.integration import MockTokenExchanger

    state = AppState(
        settings=Settings(llm_provider="mock", embedding_provider="mock",
                          reputation_checks_enabled=True),
        exchanger=MockTokenExchanger())
    c = TestClient(create_app(state=state))
    h = _register(c)
    out = c.get("/api/v1/companies/Cisco/reputation", headers=h).json()
    assert out["badge"]["kind"] == "great_place"
    assert out["reputation"]["on_best_list"] is True


def test_labor_endpoint_gated_off_by_default():
    c, _ = _client()
    h = _register(c)
    assert c.get("/api/v1/companies/Acme Corp/labor", headers=h).status_code == 404


def test_labor_endpoint_without_key_is_not_checked():
    # gate on but no DOL key → the lookup is skipped entirely (no network), nothing surfaced
    state = AppState(
        settings=Settings(llm_provider="mock", embedding_provider="mock",
                          dol_checks_enabled=True),
        exchanger=MockTokenExchanger())
    c = TestClient(create_app(state=state))
    h = _register(c)
    out = c.get("/api/v1/companies/Acme Logistics/labor", headers=h).json()
    assert out["matched"] is False and out["labor"]["checked"] is False

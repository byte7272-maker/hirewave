"""Provider positioning — the 'speak to the job providers + set Jobully apart' knowledge
base and its assistant endpoint."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.automation.provider_profiles import (
    PROVIDER_POSITIONING,
    jobully_differentiators,
    provider_pitch,
    provider_positioning,
)
from jobsearch.engines.automation.providers import JOB_SITE_PROVIDERS
from jobsearch.engines.integration import MockTokenExchanger


# ---- knowledge base --------------------------------------------------------
def test_every_registry_provider_has_a_profile():
    # The positioning covers each connectable site, so the assistant is never caught
    # speechless about a site a user can connect.
    assert set(JOB_SITE_PROVIDERS) <= set(PROVIDER_POSITIONING)


def test_positioning_is_structured_and_brand_resolved():
    pos = provider_positioning("ziprecruiter", brand="Jobully")
    assert pos["label"] == "ZipRecruiter"
    assert pos["summary"] and pos["for_seekers"] and pos["common_gaps"]
    # edges resolve to concrete, brand-filled differentiators
    assert pos["jobully_edge"] and all(e["title"] and "{brand}" not in e["detail"] for e in pos["jobully_edge"])
    assert "Jobully" in pos["pitch"]
    # the ZipRecruiter reference's own complaint (noisy/low-relevance recs) is acknowledged
    assert any("skew" in g.lower() or "noise" in g.lower() for g in pos["common_gaps"])


def test_brand_is_parameterized_for_stealth():
    # Stealth mode must render the codename, never the real brand, in the pitch.
    pos = provider_positioning("indeed", brand="Project Harbor")
    assert "Project Harbor" in pos["pitch"] and "Jobully" not in pos["pitch"]
    assert all("Jobully" not in e["detail"] for e in pos["jobully_edge"])


def test_unknown_provider_falls_back_to_generic_pitch():
    assert provider_positioning("bogusboard") is None
    pitch = provider_pitch("bogusboard", brand="Jobully")
    assert "Jobully" in pitch  # never a dead end


def test_differentiators_cover_the_pillars():
    diffs = jobully_differentiators("Jobully")
    keys = {d["key"] for d in diffs}
    assert {"aggregate", "verify", "evidence_match", "delegate", "learn"} <= keys


# ---- endpoint --------------------------------------------------------------
def _client_and_token():
    client = TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))
    client.post("/api/v1/auth/register", json={"email": "a@b.com", "password": "supersecret", "full_name": "A"})
    tok = client.post("/api/v1/auth/login", json={"email": "a@b.com", "password": "supersecret"}).json()["access_token"]
    return client, {"Authorization": f"Bearer {tok}"}


def test_api_provider_positioning_known_and_generic():
    client, h = _client_and_token()
    known = client.get("/api/v1/assistant/provider-positioning", params={"provider": "ziprecruiter"}, headers=h).json()
    assert known["known"] is True and known["label"] == "ZipRecruiter"
    assert known["jobully_edge"] and known["pitch"]
    # no provider → the generic "why Jobully" answer
    generic = client.get("/api/v1/assistant/provider-positioning", headers=h).json()
    assert generic["known"] is False and generic["differentiators"] and generic["pitch"]


def test_api_provider_positioning_uses_codename_in_stealth():
    # Served brand must respect stealth mode (codename), like /branding does.
    state = AppState(settings=Settings(brand_mode="stealth"), exchanger=MockTokenExchanger())
    client = TestClient(create_app(state=state))
    client.post("/api/v1/auth/register", json={"email": "s@b.com", "password": "supersecret", "full_name": "S"})
    tok = client.post("/api/v1/auth/login", json={"email": "s@b.com", "password": "supersecret"}).json()["access_token"]
    out = client.get("/api/v1/assistant/provider-positioning", params={"provider": "linkedin"},
                     headers={"Authorization": f"Bearer {tok}"}).json()
    assert out["brand"] == "Project Harbor" and "Jobully" not in out["pitch"]


def test_api_provider_positioning_requires_auth():
    client = TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))
    assert client.get("/api/v1/assistant/provider-positioning").status_code == 401

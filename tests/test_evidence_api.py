"""A2.3 — the Vault API: list (grouped, verified first), add, edit, verify, delete,
and owner-scoping (403 across users)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger


def _client():
    state = AppState(settings=Settings(llm_provider="mock", embedding_provider="mock"),
                     exchanger=MockTokenExchanger())
    return TestClient(create_app(state=state)), state


def _register(c, email):
    c.post("/api/v1/auth/register",
           json={"email": email, "password": "supersecret", "full_name": "T"})
    tok = c.post("/api/v1/auth/login",
                 json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_add_list_grouped_and_verified_first():
    c, _ = _client()
    h = _register(c, "a@demo.com")

    # add two skills — one unverified, one verified
    c.post("/api/v1/evidence", headers=h,
           json={"kind": "skill", "skill_name": "Python", "text": "Python", "verified": False})
    c.post("/api/v1/evidence", headers=h,
           json={"kind": "skill", "skill_name": "Go", "text": "Go", "verified": True})
    c.post("/api/v1/evidence", headers=h,
           json={"kind": "employment", "company": "Globex", "title": "IT Director",
                 "text": "IT Director at Globex", "verified": True})

    vault = c.get("/api/v1/evidence", headers=h).json()
    assert vault["total"] == 3 and vault["verified"] == 2
    # employment group comes before skill group (presentation order)
    kinds = [g["kind"] for g in vault["groups"]]
    assert kinds.index("employment") < kinds.index("skill")
    skill_group = next(g for g in vault["groups"] if g["kind"] == "skill")
    assert skill_group["label"] == "Skills"
    # verified Go sorts before unverified Python
    assert [i["skill_name"] for i in skill_group["items"]] == ["Go", "Python"]


def test_manual_add_defaults_to_verified_and_stamps_time():
    c, _ = _client()
    h = _register(c, "b@demo.com")
    item = c.post("/api/v1/evidence", headers=h,
                  json={"kind": "skill", "skill_name": "Kubernetes", "text": "Kubernetes"}).json()
    assert item["verified"] is True and item["verified_at"] and item["source"] == "user_attested"
    assert item["fingerprint"]


def test_patch_edits_and_toggles_verification():
    c, _ = _client()
    h = _register(c, "c@demo.com")
    item = c.post("/api/v1/evidence", headers=h,
                  json={"kind": "accomplishment", "text": "Cut costs 27%", "verified": False}).json()
    # verify it
    v = c.patch(f"/api/v1/evidence/{item['id']}", headers=h, json={"verified": True}).json()
    assert v["verified"] is True and v["verified_at"]
    # edit text
    e = c.patch(f"/api/v1/evidence/{item['id']}", headers=h,
                json={"text": "Cut infrastructure costs 31%"}).json()
    assert e["text"] == "Cut infrastructure costs 31%"
    # unverify
    u = c.patch(f"/api/v1/evidence/{item['id']}", headers=h, json={"verified": False}).json()
    assert u["verified"] is False and u["verified_at"] is None


def test_delete_removes_item():
    c, _ = _client()
    h = _register(c, "d@demo.com")
    item = c.post("/api/v1/evidence", headers=h,
                  json={"kind": "skill", "skill_name": "Rust", "text": "Rust"}).json()
    assert c.delete(f"/api/v1/evidence/{item['id']}", headers=h).status_code == 204
    assert c.get("/api/v1/evidence", headers=h).json()["total"] == 0
    assert c.delete(f"/api/v1/evidence/{item['id']}", headers=h).status_code == 404


def test_owner_scoping_403_across_users():
    c, _ = _client()
    ha = _register(c, "owner@demo.com")
    hb = _register(c, "intruder@demo.com")
    item = c.post("/api/v1/evidence", headers=ha,
                  json={"kind": "skill", "skill_name": "Secret", "text": "Secret"}).json()

    # intruder can neither read-via-patch, edit, nor delete it
    assert c.patch(f"/api/v1/evidence/{item['id']}", headers=hb, json={"verified": False}).status_code == 403
    assert c.delete(f"/api/v1/evidence/{item['id']}", headers=hb).status_code == 403
    # and it isn't in the intruder's vault
    assert c.get("/api/v1/evidence", headers=hb).json()["total"] == 0


def test_missing_item_is_404():
    c, _ = _client()
    h = _register(c, "e@demo.com")
    assert c.patch("/api/v1/evidence/ev_nope", headers=h, json={"verified": True}).status_code == 404


def test_requires_auth():
    c, _ = _client()
    assert c.get("/api/v1/evidence").status_code in (401, 403)


def test_fit_brief_carries_attributed_narrative():
    # A2.4 wiring: the fit-brief exposes attributed_narrative; with a populated vault the
    # narrative sentences come back as AttributedLines (status present on each).
    c, _ = _client()
    h = _register(c, "fb@demo.com")
    c.put("/api/v1/users/me", headers=h, json={"skills": ["Python", "FastAPI", "PostgreSQL"]})
    job = {"source_platform": "linkedin", "title": "Senior Backend Engineer", "company": "Globex",
           "description": "Python FastAPI PostgreSQL AWS 6+ years",
           "requirements": ["Python", "FastAPI", "PostgreSQL"], "url": "https://x/1"}
    c.post("/api/v1/jobs/ingest", headers=h, json={"jobs": [job]})
    jid = c.get("/api/v1/jobs/matches", headers=h).json()[0]["job_id"]
    md = (b"**F**\n## Experience\n**Backend Engineer at Globex** (2019 - Present)\n"
          b"- Built Python FastAPI services on PostgreSQL\n## Skills\nPython, FastAPI, PostgreSQL")
    c.post("/api/v1/resumes/upload", headers=h, files={"file": ("r.md", md, "text/markdown")})

    fb = c.get(f"/api/v1/jobs/{jid}/fit-brief", headers=h).json()
    assert "attributed_narrative" in fb
    assert all(ln["status"] in ("sourced", "needs_check", "proposed") for ln in fb["attributed_narrative"])

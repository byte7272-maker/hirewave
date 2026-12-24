"""Recruiter contacts — a per-user CRM: add contacts, move them through a relationship
pipeline, log touchpoints, and set follow-up reminders, all scoped to the owner.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.models import RecruiterContact, RecruiterInteraction
from jobsearch.models.common import utcnow


# ---- the model -------------------------------------------------------------
def test_log_interaction_orders_newest_first_and_advances_last_contacted():
    c = RecruiterContact(user_id="u1", name="Dana")
    assert c.last_contacted_at is None
    old = utcnow() - timedelta(days=3)
    new = utcnow()
    c.log_interaction(RecruiterInteraction(kind="call", note="intro call", at=old))
    c.log_interaction(RecruiterInteraction(kind="email", note="followed up", at=new))
    assert [i.note for i in c.interactions] == ["followed up", "intro call"]  # newest first
    assert c.last_contacted_at == new


def test_invalid_stage_and_kind_fall_back_to_defaults():
    c = RecruiterContact(user_id="u1", name="Dana")
    i = c.log_interaction(RecruiterInteraction(kind="smoke-signal", note=""))
    assert i.kind == "note"  # unknown kind → default


def test_follow_up_overdue():
    c = RecruiterContact(user_id="u1", name="Dana")
    assert c.follow_up_overdue() is False  # none set
    c.follow_up_at = utcnow() - timedelta(hours=1)
    assert c.follow_up_overdue() is True
    c.follow_up_at = utcnow() + timedelta(days=1)
    assert c.follow_up_overdue() is False


# ---- the endpoints ---------------------------------------------------------
def _client():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="rec@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "R"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_list_requires_auth():
    _, c = _client()
    assert c.get("/api/v1/recruiters").status_code == 401


def test_create_requires_a_name():
    _, c = _client()
    h = _auth(c)
    assert c.post("/api/v1/recruiters", json={"name": "  "}, headers=h).status_code == 400


def test_create_get_and_list_roundtrip():
    _, c = _client()
    h = _auth(c)
    created = c.post("/api/v1/recruiters", headers=h, json={
        "name": "Dana Lee", "agency": "Acme Talent", "title": "Technical Recruiter",
        "email": "dana@acme.com", "specialties": ["backend", "fintech", ""],
        "source": "LinkedIn", "stage": "contacted",
    }).json()
    assert created["stage"] == "contacted" and created["specialties"] == ["backend", "fintech"]
    cid = created["id"]
    got = c.get(f"/api/v1/recruiters/{cid}", headers=h).json()
    assert got["name"] == "Dana Lee" and got["agency"] == "Acme Talent"
    listed = c.get("/api/v1/recruiters", headers=h).json()
    assert [x["id"] for x in listed] == [cid]


def test_contacts_are_private_to_their_owner():
    _, c = _client()
    h1 = _auth(c, "owner@x.com")
    h2 = _auth(c, "other@x.com")
    cid = c.post("/api/v1/recruiters", json={"name": "Dana"}, headers=h1).json()["id"]
    assert c.get(f"/api/v1/recruiters/{cid}", headers=h2).status_code == 404
    assert c.patch(f"/api/v1/recruiters/{cid}", json={"notes": "x"}, headers=h2).status_code == 404
    assert c.delete(f"/api/v1/recruiters/{cid}", headers=h2).status_code == 404
    # The owner still sees it; the other user's list is empty.
    assert c.get("/api/v1/recruiters", headers=h2).json() == []
    assert c.get(f"/api/v1/recruiters/{cid}", headers=h1).status_code == 200


def test_patch_is_partial_and_normalizes_stage():
    _, c = _client()
    h = _auth(c)
    cid = c.post("/api/v1/recruiters", json={"name": "Dana", "stage": "new"}, headers=h).json()["id"]
    out = c.patch(f"/api/v1/recruiters/{cid}", headers=h,
                  json={"stage": "not-a-stage", "notes": "warm lead"}).json()
    assert out["stage"] == "new" and out["notes"] == "warm lead" and out["name"] == "Dana"
    # A blank name is rejected.
    assert c.patch(f"/api/v1/recruiters/{cid}", json={"name": ""}, headers=h).status_code == 400


def test_logging_an_interaction_tracks_history_and_can_advance_stage():
    _, c = _client()
    h = _auth(c)
    cid = c.post("/api/v1/recruiters", json={"name": "Dana", "stage": "contacted"}, headers=h).json()["id"]
    out = c.post(f"/api/v1/recruiters/{cid}/interactions", headers=h,
                 json={"kind": "call", "note": "screened me", "stage": "interviewing"}).json()
    assert out["stage"] == "interviewing"
    assert len(out["interactions"]) == 1 and out["interactions"][0]["kind"] == "call"
    assert out["last_contacted_at"] is not None


def test_list_filter_search_and_sort():
    _, c = _client()
    h = _auth(c)
    c.post("/api/v1/recruiters", json={"name": "Dana", "agency": "Acme", "stage": "active",
                                       "specialties": ["backend"]}, headers=h)
    c.post("/api/v1/recruiters", json={"name": "Sam", "agency": "Globex", "stage": "archived",
                                       "specialties": ["design"]}, headers=h)
    # Filter by stage.
    active = c.get("/api/v1/recruiters?stage=active", headers=h).json()
    assert [x["name"] for x in active] == ["Dana"]
    # Search hits agency/specialty.
    assert [x["name"] for x in c.get("/api/v1/recruiters?q=globex", headers=h).json()] == ["Sam"]
    assert [x["name"] for x in c.get("/api/v1/recruiters?q=backend", headers=h).json()] == ["Dana"]
    # Sort by name.
    assert [x["name"] for x in c.get("/api/v1/recruiters?sort=name", headers=h).json()] == ["Dana", "Sam"]


def test_summary_counts_by_stage_and_overdue_follow_ups():
    state, c = _client()
    h = _auth(c)
    uid = state.users.find(email="rec@x.com")[0].id
    c.post("/api/v1/recruiters", json={"name": "Dana", "stage": "active"}, headers=h)
    c.post("/api/v1/recruiters", json={"name": "Sam", "stage": "active"}, headers=h)
    # One contact with an overdue follow-up (seed directly to control the time).
    state.recruiter_contacts.add(RecruiterContact(
        user_id=uid, name="Pat", stage="contacted",
        follow_up_at=utcnow() - timedelta(hours=2)))
    s = c.get("/api/v1/recruiters/summary", headers=h).json()
    assert s["total"] == 3
    assert s["by_stage"]["active"] == 2 and s["by_stage"]["contacted"] == 1
    assert s["follow_ups_due"] == 1


def test_stages_vocab_is_served():
    _, c = _client()
    h = _auth(c)
    v = c.get("/api/v1/recruiters/stages", headers=h).json()
    assert "new" in v["stages"] and "placed" in v["stages"]
    assert "call" in v["interaction_kinds"]


def test_delete_removes_the_contact():
    _, c = _client()
    h = _auth(c)
    cid = c.post("/api/v1/recruiters", json={"name": "Dana"}, headers=h).json()["id"]
    assert c.delete(f"/api/v1/recruiters/{cid}", headers=h).status_code == 204
    assert c.get(f"/api/v1/recruiters/{cid}", headers=h).status_code == 404

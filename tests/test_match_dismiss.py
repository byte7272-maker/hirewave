"""Remove-from-matches: a user can drop a match with a pre-populated reason. The job stays
off the list until un-dismissed, and the reason is fed to the ranker as a dismiss signal."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger


def _client():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="dismiss@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "D"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_dismiss_reasons_endpoint_lists_the_chip_options():
    _, c = _client()
    h = _auth(c, email="reasons@x.com")
    reasons = c.get("/api/v1/jobs/matches/dismiss-reasons", headers=h).json()
    codes = {r["code"] for r in reasons}
    assert {"salary_too_low", "wrong_level", "not_my_field", "other"} <= codes
    # every reason carries a human label for the UI
    assert all(r["label"] for r in reasons)


def test_dismiss_removes_match_and_undo_restores_it():
    _, c = _client()
    h = _auth(c, email="flow@x.com")
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    assert matches, "fresh account should have sample matches to dismiss"
    target = matches[0]["job_id"]

    r = c.post(f"/api/v1/jobs/matches/{target}/dismiss", headers=h, json={"reason": "salary_too_low"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["reason"] == "salary_too_low" and body["dismissed_count"] == 1

    after = c.get("/api/v1/jobs/matches", headers=h).json()
    assert target not in {m["job_id"] for m in after}

    # undo → the job comes back on the next load
    un = c.delete(f"/api/v1/jobs/matches/{target}/dismiss", headers=h)
    assert un.status_code == 204
    restored = c.get("/api/v1/jobs/matches", headers=h).json()
    assert target in {m["job_id"] for m in restored}


def test_dismiss_rejects_unknown_reason():
    _, c = _client()
    h = _auth(c, email="badreason@x.com")
    target = c.get("/api/v1/jobs/matches", headers=h).json()[0]["job_id"]
    r = c.post(f"/api/v1/jobs/matches/{target}/dismiss", headers=h, json={"reason": "because"})
    assert r.status_code == 422


def test_dismiss_unknown_job_is_404():
    _, c = _client()
    h = _auth(c, email="nojob@x.com")
    r = c.post("/api/v1/jobs/matches/job_does_not_exist/dismiss", headers=h, json={"reason": "other"})
    assert r.status_code == 404

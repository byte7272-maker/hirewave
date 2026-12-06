"""B2 — the receipts API: owner-scoped reads, integrity verify, append-only void."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.models import AnswerRecord, ProvenanceRecord, ReceiptAuthorization


def _client():
    state = AppState(settings=Settings(llm_provider="mock", embedding_provider="mock"),
                     exchanger=MockTokenExchanger())
    return TestClient(create_app(state=state)), state


def _register(c, email="a@demo.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "T"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _seed_receipt(state, user_id, *, application_id="app1", job_id="job1", status="sourced"):
    """Write a receipt straight through the engine (the submission-path wiring is a later
    commit); the API reads/verifies/voids it the same way regardless of who wrote it."""
    snap = state.receipt_engine.snapshot_doc(
        doc_type="resume", doc_id="res1", version=1, title="CV", text="Shipped X, cutting cost 30%.")
    return state.receipt_engine.record(
        user_id=user_id, application_id=application_id, job_id=job_id, job_title="Staff Eng",
        company="Globex", channel="greenhouse", delivery_status="submitted",
        provenance=ProvenanceRecord(source="greenhouse", trust=85, jd_captured=True),
        documents=[snap],
        answers=[AnswerRecord(question="Why?", answer="Because.", status=status, evidence_ids=["ev_1"])],
        authorization=ReceiptAuthorization(mode="user_approved", approved_by="user"))


def _uid(c, h):
    return c.get("/api/v1/users/me", headers=h).json()["id"]


def test_list_and_get_are_owner_scoped():
    c, state = _client()
    h = _register(c)
    r = _seed_receipt(state, _uid(c, h))
    lst = c.get("/api/v1/receipts", headers=h).json()
    assert lst["count"] == 1 and lst["receipts"][0]["id"] == r.id
    got = c.get(f"/api/v1/receipts/{r.id}", headers=h).json()
    assert got["company"] == "Globex" and got["all_claims_supported"] is True

    # another user can't see or fetch it
    h2 = _register(c, email="b@demo.com")
    assert c.get("/api/v1/receipts", headers=h2).json()["count"] == 0
    assert c.get(f"/api/v1/receipts/{r.id}", headers=h2).status_code == 403


def test_verify_endpoint_confirms_integrity():
    c, state = _client()
    h = _register(c)
    r = _seed_receipt(state, _uid(c, h))
    out = c.get(f"/api/v1/receipts/{r.id}/verify", headers=h).json()
    assert out["ok"] is True and out["integrity_ok"] is True and out["chain_ok"] is True


def test_application_receipt_lookup():
    c, state = _client()
    h = _register(c)
    _seed_receipt(state, _uid(c, h), application_id="appZ", job_id="jobZ")
    got = c.get("/api/v1/applications/appZ/receipt", headers=h).json()
    assert got["application_id"] == "appZ" and got["job_id"] == "jobZ"
    # no receipt -> 404
    assert c.get("/api/v1/applications/nope/receipt", headers=h).status_code == 404


def test_download_snapshot_returns_the_exact_submitted_doc():
    c, state = _client()
    h = _register(c)
    r = _seed_receipt(state, _uid(c, h))
    resp = c.get(f"/api/v1/receipts/{r.id}/documents/0", headers=h)
    assert resp.status_code == 200 and b"cutting cost 30%" in resp.content


def test_void_is_append_only():
    c, state = _client()
    h = _register(c)
    r = _seed_receipt(state, _uid(c, h))
    out = c.post(f"/api/v1/receipts/{r.id}/void", headers=h, json={"reason": "wrong version"}).json()
    assert out["void"]["voids_receipt_id"] == r.id
    assert out["original"]["voided_by_id"] == out["void"]["id"]
    # both records are now listed (append-only trail); the application has no current receipt
    assert c.get("/api/v1/receipts", headers=h).json()["count"] == 2
    assert c.get(f"/api/v1/applications/{r.application_id}/receipt", headers=h).status_code == 404


def test_submitting_writes_a_receipt_and_a_resubmit_is_blocked():
    """End-to-end through the real submission path: one submit writes one receipt; an
    identical re-submit is blocked by the duplicate guard and writes no second receipt."""
    c, _ = _client()
    h = _register(c, email="flow@demo.com")
    c.put("/api/v1/users/me/profile", headers=h, json={"skills": ["Python"]})
    c.post("/api/v1/job-search/run", headers=h, json={"role": "python engineer", "location": "NYC", "remote": True})
    job_id = c.get("/api/v1/jobs", headers=h).json()[0]["id"]
    resume = c.post("/api/v1/resumes/upload", headers=h,
                    files={"file": ("cv.md", b"# CV\nSenior Python engineer.", "text/markdown")}).json()
    c.put(f"/api/v1/resumes/{resume['id']}", headers=h, json={"approved": True})
    app = c.post("/api/v1/applications", headers=h,
                 json={"job_posting_id": job_id, "resume_id": resume["id"]}).json()

    first = c.put(f"/api/v1/applications/{app['id']}/submit", headers=h, json={}).json()
    assert first["success"] is True
    rec = c.get(f"/api/v1/applications/{app['id']}/receipt", headers=h).json()
    assert rec["delivery_status"] == "submitted"
    assert rec["authorization"]["mode"] == "user_approved"
    assert rec["documents"] and rec["documents"][0]["content_hash"]
    assert rec["all_claims_supported"] is True
    assert c.get("/api/v1/receipts", headers=h).json()["count"] == 1

    # an identical re-submit is refused, and no second receipt is written
    again = c.put(f"/api/v1/applications/{app['id']}/submit", headers=h, json={}).json()
    assert again["success"] is False and "duplicate" in again["message"].lower()
    assert c.get("/api/v1/receipts", headers=h).json()["count"] == 1


def test_requires_auth():
    c, _ = _client()
    assert c.get("/api/v1/receipts").status_code in (401, 403)

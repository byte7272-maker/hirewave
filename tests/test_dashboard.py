"""Dashboard summary — real aggregated counts (never placeholder data)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.integration import MockTokenExchanger


def _client():
    return TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))


def _auth(client, email="dash@demo.com"):
    client.post("/api/v1/auth/register", json={"email": email, "password": "supersecret12", "full_name": "D"})
    tok = client.post("/api/v1/auth/login", json={"email": email, "password": "supersecret12"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_fresh_account_is_all_zeros():
    client = _client()
    h = _auth(client)
    d = client.get("/api/v1/dashboard/summary", headers=h).json()
    assert d["matches"]["total"] == 0 and d["matches"]["top"] is None
    assert d["applications"]["total"] == 0
    assert d["interviews"] == 0 and d["resumes"] == 0 and d["highlights"] == 0
    assert d["connected_apps"]["count"] == 0
    assert d["profile_complete"] is False
    assert d["recent_activity"] == []
    assert d["weekly_goal"]["target"] == 5 and d["weekly_goal"]["done"] == 0


def test_counts_reflect_real_activity():
    client = _client()
    h = _auth(client)
    client.put("/api/v1/users/me/profile", headers=h, json={"skills": ["Python", "FastAPI"]})
    # a résumé + a highlight + a mock interview + a search (→ matches) + a connected site
    client.post("/api/v1/resumes/upload", headers=h, files={"file": ("cv.md", b"# CV\nPython", "text/markdown")})
    client.post("/api/v1/experience", headers=h, json={"content": "Led the billing migration, cutting latency 40%."})
    client.post("/api/v1/interview/mock/start", headers=h, json={"difficulty": "easy", "max_questions": 2})
    client.post("/api/v1/job-search/run", headers=h, json={"role": "python engineer", "location": "NYC", "remote": True})
    client.post("/api/v1/auto-apply/sessions", headers=h,
                json={"provider": "linkedin", "storage_state": "{\"cookies\":[]}", "label": "me@x"})

    d = client.get("/api/v1/dashboard/summary", headers=h).json()
    assert d["resumes"] == 1
    assert d["highlights"] == 1
    assert d["interviews"] == 1
    assert d["matches"]["total"] >= 1 and d["matches"]["top"] is not None
    # the featured top-match card carries a logo + link for display
    assert "company_logo" in d["matches"]["top"] and "url" in d["matches"]["top"]
    assert d["connected_apps"]["count"] == 1 and "linkedin" in d["connected_apps"]["providers"]
    assert d["profile_complete"] is True


def test_applications_by_status():
    client = _client()
    h = _auth(client)
    client.post("/api/v1/job-search/run", headers=h, json={"role": "dev", "location": "NYC", "remote": True})
    job_id = client.get("/api/v1/jobs", headers=h).json()[0]["id"]
    client.post("/api/v1/applications", headers=h, json={"job_posting_id": job_id})
    d = client.get("/api/v1/dashboard/summary", headers=h).json()
    assert d["applications"]["total"] == 1
    assert sum(d["applications"]["by_status"].values()) == 1


def test_weekly_goal_counts_this_weeks_activity():
    client = _client()
    h = _auth(client)
    # a mock interview started now counts toward this week
    client.post("/api/v1/interview/mock/start", headers=h, json={"difficulty": "easy", "max_questions": 2})
    d = client.get("/api/v1/dashboard/summary", headers=h).json()
    wg = d["weekly_goal"]
    assert wg["target"] == 5
    assert wg["interviews_this_week"] == 1
    assert wg["done"] == 0  # 'done' tracks submitted applications; none yet


def test_requires_auth():
    assert _client().get("/api/v1/dashboard/summary").status_code == 401


def test_briefing_fresh_account_guides_not_zeros():
    client = _client()
    h = _auth(client, email="brief-empty@demo.com")
    b = client.get("/api/v1/dashboard/briefing", headers=h).json()
    assert b["empty_state"] is True
    assert b["strong_matches"] == 0 and b["ready_to_apply"] == 0
    # a concrete, non-empty recommendation even with no data
    assert isinstance(b["recommendation"], str) and len(b["recommendation"]) > 10
    assert "pipeline" in b and "needs_you" in b


def test_briefing_reconciles_with_matches_and_applications():
    client = _client()
    h = _auth(client, email="brief-live@demo.com")
    client.put("/api/v1/users/me/profile", headers=h, json={"skills": ["Python", "FastAPI"]})
    client.post("/api/v1/resumes/upload", headers=h,
                files={"file": ("cv.md", b"# CV\nSenior Python engineer. FastAPI, Postgres.", "text/markdown")})
    client.post("/api/v1/job-search/run", headers=h, json={"role": "python engineer", "location": "NYC", "remote": True})

    d = client.get("/api/v1/dashboard/summary", headers=h).json()
    b = client.get("/api/v1/dashboard/briefing", headers=h).json()
    # strong-match count agrees with the dashboard summary (same dedup/strong basis)
    assert b["strong_matches"] == d["matches"]["strong"]
    assert b["empty_state"] is False
    # buckets never exceed the ranked total shown on the summary
    assert b["ready_to_apply"] + b["prep"] + b["needs_verify"] + b["set_aside"] <= d["matches"]["total"]


def test_briefing_requires_auth():
    assert _client().get("/api/v1/dashboard/briefing").status_code == 401


def test_dashboard_and_matches_agree_on_score_without_resume_id():
    # Fundamental-flaw guard: the same job must not show two different scores across the
    # dashboard (which ranks against the latest résumé) and the Matches list. The Matches
    # endpoint now defaults to that same résumé when the caller passes no resume_id, so a
    # user never sees "82% here, 54% there" for one posting.
    client = _client()
    h = _auth(client, email="agree@demo.com")
    client.put("/api/v1/users/me/profile", headers=h, json={"skills": ["Python", "FastAPI"]})
    client.post(
        "/api/v1/resumes/upload", headers=h,
        files={"file": ("cv.md", b"# CV\nSenior Python engineer. FastAPI, Postgres, AWS.", "text/markdown")},
    )
    client.post("/api/v1/job-search/run", headers=h,
                json={"role": "python engineer", "location": "NYC", "remote": True})

    summary = client.get("/api/v1/dashboard/summary", headers=h).json()
    top = (summary.get("matches") or {}).get("top")
    if not top:  # no rankable jobs in this environment → nothing to compare
        return
    matches = client.get("/api/v1/jobs/matches", headers=h).json()  # NO resume_id
    by_id = {m["job_id"]: m["score"] for m in matches}
    assert top["job_id"] in by_id, "dashboard top match absent from the Matches list"
    assert by_id[top["job_id"]] == top["score"], (
        f"score mismatch: dashboard {top['score']} vs matches {by_id[top['job_id']]}"
    )

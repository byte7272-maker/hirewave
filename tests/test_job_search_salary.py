"""The salary filter on POST /job-search/run: a pay ask trims the surfaced jobs to those
whose known salary meets the range, keeps unlisted-salary postings (counted separately), and
echoes the range back — so "search for IT director jobs with $150k+" returns the right set."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.integration import MockTokenExchanger


def _client_and_state():
    state = AppState(exchanger=MockTokenExchanger())
    return TestClient(create_app(state=state)), state


def _auth(client):
    client.post("/api/v1/auth/register",
                json={"email": "a@b.com", "password": "supersecret", "full_name": "A"})
    tok = client.post("/api/v1/auth/login",
                      json={"email": "a@b.com", "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_salary_floor_filters_and_echoes():
    client, state = _client_and_state()
    h = _auth(client)
    body = {"role": "IT director", "remote": True}

    baseline = client.post("/api/v1/job-search/run", headers=h, json=body).json()
    assert baseline["matched_job_ids"]
    assert baseline["salary_min"] is None  # no filter → fields stay null

    filtered = client.post("/api/v1/job-search/run", headers=h,
                           json={**body, "salary_min": 150000}).json()
    assert filtered["salary_min"] == 150000 and filtered["salary_max"] is None
    # every surfaced job either lists no salary (unknown) or clears the floor
    for jid in filtered["matched_job_ids"]:
        sr = getattr(state.jobs.get(jid), "salary_range", None)
        assert sr is None or sr.maximum is None or sr.maximum >= 150000
    # counts reconcile with the surfaced set, and the floor actually removed the low bands
    assert filtered["salary_matched"] + filtered["salary_unknown"] == len(filtered["matched_job_ids"])
    assert filtered["salary_matched"] >= 1
    assert len(filtered["matched_job_ids"]) < len(baseline["matched_job_ids"])


def test_impossible_floor_drops_all_known_salaries():
    client, state = _client_and_state()
    h = _auth(client)
    out = client.post("/api/v1/job-search/run", headers=h,
                      json={"role": "IT director", "remote": True, "salary_min": 10_000_000}).json()
    assert out["salary_matched"] == 0
    # anything still surfaced listed no salary (kept, not silently dropped)
    for jid in out["matched_job_ids"]:
        sr = getattr(state.jobs.get(jid), "salary_range", None)
        assert sr is None or (sr.minimum is None and sr.maximum is None)


def test_ceiling_filters_out_higher_bands():
    client, state = _client_and_state()
    h = _auth(client)
    out = client.post("/api/v1/job-search/run", headers=h,
                      json={"role": "IT director", "remote": True, "salary_max": 100000}).json()
    assert out["salary_max"] == 100000
    for jid in out["matched_job_ids"]:
        sr = getattr(state.jobs.get(jid), "salary_range", None)
        assert sr is None or sr.minimum is None or sr.minimum <= 100000

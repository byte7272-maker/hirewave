"""The assistant status-report endpoint — the concrete action behind the dashboard's
'Want a quick status report?' offer (intent status_report). It must return a
ready-to-speak summary and the figures to highlight, for any account."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger


def _app():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="status@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "S"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_status_report_is_speakable_for_a_fresh_account():
    _, c = _app()
    h = _auth(c)
    r = c.get("/api/v1/assistant/status", headers=h)
    assert r.status_code == 200
    body = r.json()
    # A spoken line always comes back — the button is never a no-op.
    assert body["reply"].strip()
    assert body["headline"].strip()
    # Figures to show/highlight, each well-formed.
    assert body["items"] and all(i.get("label") and i.get("highlight") for i in body["items"])
    labels = {i["label"] for i in body["items"]}
    assert {"Matches", "Applications", "Interviews", "Weekly goal"} <= labels


def test_status_report_requires_auth():
    _, c = _app()
    assert c.get("/api/v1/assistant/status").status_code == 401


# --- ② status now DIRECTS, not just describes --------------------------------
def test_status_report_appends_the_next_move():
    _, c = _app()
    h = _auth(c, email="statusnext@x.com")
    body = c.get("/api/v1/assistant/status", headers=h).json()
    ns = body.get("next_step")
    assert ns and ns["reply"]
    # the spoken status ends with the one concrete next move (describe → direct)
    assert ns["reply"] in body["reply"]
    assert "kind" in ns  # structured, with the action to run it


# --- ① the pipeline-grounded "what should I do next?" answer -----------------
def test_next_step_endpoint_leads_with_the_blocker_for_a_fresh_account():
    _, c = _app()
    h = _auth(c, email="nextstep@x.com")
    r = c.get("/api/v1/assistant/next-step", headers=h)
    assert r.status_code == 200
    b = r.json()
    assert b["reply"].strip() and b["headline"].strip()
    # a brand-new account's blocker is "set your preferences" — and it's flagged as a blocker
    assert b["kind"] == "preferences" and b["is_blocker"] is True
    assert b["action"] == {"intent": "navigate", "slots": {"section": "onboarding"}}


def test_next_step_endpoint_requires_auth():
    _, c = _app()
    assert c.get("/api/v1/assistant/next-step").status_code == 401


def test_interpret_answers_what_should_i_do_next_with_a_grounded_move():
    _, c = _app()
    h = _auth(c, email="interpnext@x.com")
    r = c.post("/api/v1/assistant/interpret", headers=h,
               json={"transcript": "what should I do next?"})
    assert r.status_code == 200
    b = r.json()
    assert b["intent"] == "answer_question" and b["slots"].get("topic") == "next_step"
    # the reply is the real, pipeline-grounded recommendation (not a generic fallback)…
    assert "preference" in b["reply"].lower()
    # …and it arms a runnable offer so a following "yes" acts on it
    assert b.get("offer") and b["offer"].get("on_yes", {}).get("intent")


def test_status_report_mentions_preferences_when_unset():
    _, c = _app()
    h = _auth(c)
    body = c.get("/api/v1/assistant/status", headers=h).json()
    # A brand-new account has no matches and no preferences — the status says so
    # (so the user knows WHY, and what to do), rather than a bare "0 matches".
    assert body["needs_preferences"] is True
    assert "preference" in body["reply"].lower()

"""A3.2 — the Authority API: read the catalog + rules, move a tier (floor/locked enforced),
add/remove bounded delegation rules."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger


def _client():
    state = AppState(settings=Settings(llm_provider="mock", embedding_provider="mock"),
                     exchanger=MockTokenExchanger())
    return TestClient(create_app(state=state)), state


def _register(c, email="a@demo.com"):
    c.post("/api/v1/auth/register",
           json={"email": email, "password": "supersecret", "full_name": "T"})
    tok = c.post("/api/v1/auth/login",
                 json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_get_returns_catalog_with_effective_tiers():
    c, _ = _client()
    h = _register(c)
    out = c.get("/api/v1/authority", headers=h).json()
    keys = {a["key"]: a for a in out["actions"]}
    assert keys["submit_application"]["effective"] == "ask"
    assert keys["submit_application"]["can_delegate"] is True
    assert keys["enter_credentials"]["locked"] is True
    assert keys["discover_jobs"]["effective"] == "may"
    assert out["delegations"] == []


def test_put_tightens_a_tier():
    c, _ = _client()
    h = _register(c)
    out = c.put("/api/v1/authority/submit_application", headers=h, json={"tier": "never"}).json()
    keys = {a["key"]: a for a in out["actions"]}
    assert keys["submit_application"]["effective"] == "never"
    # persists across a fresh read
    out2 = c.get("/api/v1/authority", headers=h).json()
    assert {a["key"]: a for a in out2["actions"]}["submit_application"]["effective"] == "never"


def test_put_rejects_below_floor_and_locked():
    c, _ = _client()
    h = _register(c)
    assert c.put("/api/v1/authority/submit_application", headers=h,
                 json={"tier": "may"}).status_code == 400          # below ask floor
    assert c.put("/api/v1/authority/enter_credentials", headers=h,
                 json={"tier": "ask"}).status_code == 400           # locked
    assert c.put("/api/v1/authority/no_such_action", headers=h,
                 json={"tier": "never"}).status_code == 400


def test_add_and_remove_delegation_rule():
    c, _ = _client()
    h = _register(c)
    created = c.post("/api/v1/authority/delegations", headers=h, json={
        "action_key": "submit_application",
        "predicate": {"role_families": ["infrastructure"], "min_trust": 70},
    })
    assert created.status_code == 201
    dels = created.json()["delegations"]
    assert len(dels) == 1 and dels[0]["action_key"] == "submit_application"
    rule_id = dels[0]["id"]

    # remove it
    removed = c.delete(f"/api/v1/authority/delegations/{rule_id}", headers=h)
    assert removed.status_code == 200 and removed.json()["delegations"] == []
    # removing again is 404
    assert c.delete(f"/api/v1/authority/delegations/{rule_id}", headers=h).status_code == 404


def test_delegation_rejected_for_locked_or_may_action():
    c, _ = _client()
    h = _register(c)
    # locked invariant
    assert c.post("/api/v1/authority/delegations", headers=h,
                  json={"action_key": "enter_credentials"}).status_code == 400
    # a may-floor action needs no authorization
    assert c.post("/api/v1/authority/delegations", headers=h,
                  json={"action_key": "discover_jobs"}).status_code == 400
    # unknown action
    assert c.post("/api/v1/authority/delegations", headers=h,
                  json={"action_key": "nope"}).status_code == 400


def test_requires_auth():
    c, _ = _client()
    assert c.get("/api/v1/authority").status_code in (401, 403)


# ---- A3.3 enforcement surfaced through /assistant/interpret ----

def test_interpret_carries_the_authority_decision():
    c, _ = _client()
    h = _register(c)
    # an ask-tier action -> confirm
    out = c.post("/api/v1/assistant/interpret", headers=h,
                 json={"transcript": "apply to this job"}).json()
    a = out.get("authority") or {}
    assert a.get("action_key") == "submit_application"
    assert a.get("effective_tier") == "ask" and a.get("decision") == "confirm"


def test_interpret_authority_reflects_a_user_tightening():
    c, state = _client()
    h = _register(c)
    # user turns submit off -> interpret now refuses it
    assert c.put("/api/v1/authority/submit_application", headers=h,
                 json={"tier": "never"}).status_code == 200
    out = c.post("/api/v1/assistant/interpret", headers=h,
                 json={"transcript": "apply to this job"}).json()
    assert (out.get("authority") or {}).get("decision") == "refuse"


def test_interpret_leaves_read_intents_ungated():
    c, _ = _client()
    h = _register(c)
    out = c.post("/api/v1/assistant/interpret", headers=h,
                 json={"transcript": "show my matches"}).json()
    # a navigate/read intent carries no authority gate
    assert out.get("authority") in (None, {})

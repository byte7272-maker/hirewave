from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.engines.prompt_history import MAX_PER_CONTEXT, PromptHistory
from jobsearch.store import InMemoryRepository


# -- engine unit tests ------------------------------------------------------
def _hist():
    return PromptHistory(repo=InMemoryRepository(id_attr="id"))


def test_record_and_latest_roundtrip():
    h = _hist()
    h.record(user_id="u1", context="compose_bullets", text="Add a bullet about AI at scale")
    latest = h.latest("u1", "compose_bullets")
    assert latest is not None and latest.text == "Add a bullet about AI at scale"


def test_recent_is_newest_first_and_scoped_per_user_and_context():
    h = _hist()
    h.record(user_id="u1", context="compose_bullets", text="first")
    h.record(user_id="u1", context="compose_bullets", text="second")
    h.record(user_id="u1", context="rephrase", text="other box")
    h.record(user_id="u2", context="compose_bullets", text="someone else")
    texts = [e.text for e in h.recent("u1", "compose_bullets")]
    assert texts == ["second", "first"]          # newest first, this box only
    assert [e.text for e in h.recent("u1", "rephrase")] == ["other box"]
    assert [e.text for e in h.recent("u2", "compose_bullets")] == ["someone else"]


def test_identical_prompt_is_bumped_not_duplicated():
    h = _hist()
    h.record(user_id="u1", context="compose_bullets", text="keep me")
    h.record(user_id="u1", context="compose_bullets", text="another")
    h.record(user_id="u1", context="compose_bullets", text="keep me")  # repeat
    texts = [e.text for e in h.recent("u1", "compose_bullets")]
    assert texts == ["keep me", "another"]       # de-duped and moved to the top


def test_empty_prompt_is_ignored():
    h = _hist()
    assert h.record(user_id="u1", context="compose_bullets", text="   ") is None
    assert h.recent("u1", "compose_bullets") == []


def test_history_is_bounded_per_context():
    h = _hist()
    for i in range(MAX_PER_CONTEXT + 8):
        h.record(user_id="u1", context="compose_bullets", text=f"prompt {i}")
    entries = h.recent("u1", "compose_bullets", limit=100)
    assert len(entries) == MAX_PER_CONTEXT
    assert entries[0].text == f"prompt {MAX_PER_CONTEXT + 7}"   # newest kept
    assert all("prompt 0" != e.text for e in entries)           # oldest pruned


# -- API --------------------------------------------------------------------
def _auth(client, email="ph@demo.com"):
    client.post("/api/v1/auth/register", json={"email": email, "password": "supersecret12", "full_name": "PH"})
    tok = client.post("/api/v1/auth/login", json={"email": email, "password": "supersecret12"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _upload(client, h, text="Experience\n- Managed IT operations"):
    return client.post(
        "/api/v1/resumes/upload", headers=h,
        files={"file": ("cv.md", text.encode(), "text/markdown")},
    ).json()


def test_compose_bullets_records_the_prompt_and_recent_returns_it():
    client = TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))
    h = _auth(client)
    rid = _upload(client, h)["id"]
    # Before any ask: nothing remembered.
    r0 = client.get("/api/v1/resumes/prompts/recent", headers=h)
    assert r0.status_code == 200 and r0.json()["latest"] == "" and r0.json()["prompts"] == []
    # Ask the AI for a bullet -> the prompt is remembered.
    ask = "Add a bullet about leading our migration to the cloud"
    client.post(f"/api/v1/resumes/{rid}/compose-bullets", headers=h, json={"instruction": ask})
    r1 = client.get("/api/v1/resumes/prompts/recent", headers=h)
    body = r1.json()
    assert r1.status_code == 200
    assert body["context"] == "compose_bullets"
    assert body["latest"] == ask                       # restore-on-reload value
    assert [p["text"] for p in body["prompts"]] == [ask]


def test_recent_prompts_is_private_to_the_user():
    client = TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))
    ha = _auth(client, "a-ph@demo.com")
    rid = _upload(client, ha)["id"]
    client.post(f"/api/v1/resumes/{rid}/compose-bullets", headers=ha,
                json={"instruction": "A private ask"})
    hb = _auth(client, "b-ph@demo.com")
    assert client.get("/api/v1/resumes/prompts/recent", headers=hb).json()["prompts"] == []

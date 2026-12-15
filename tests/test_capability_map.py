"""The capability map — a full-view, collapsible board of what the assistant can do, organized
by the app's major functions, goal-aware, and doubling as the setup wizard."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.assistant.capabilities import CAPABILITIES, capability_map
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.models import CampaignScope, JobPosting, Resume, UserProfile


# ---- the pure builder -----------------------------------------------------
def test_capability_map_groups_major_functions_with_launchable_chips():
    m = capability_map()
    keys = [g["key"] for g in m["groups"]]
    assert keys == ["home", "discover", "documents", "apply", "prepare"]
    for g in m["groups"]:
        assert g["title"] and g["subtitle"] and g["purpose"] and g["chips"]
        assert all(s in CAPABILITIES for s in g["sections"])  # no phantom sections
        for chip in g["chips"]:
            assert chip["label"] and chip["intent"] and "slots" in chip and chip["section"]
    # The apply group gathers campaigns + auto-apply.
    apply = next(g for g in m["groups"] if g["key"] == "apply")
    assert set(apply["sections"]) == {"campaigns", "auto_apply"}
    assert any(c["slots"].get("playbook") == "campaign" for c in apply["chips"])


def test_each_group_exposes_one_launchable_primary_door():
    # P376: the minimal board renders ONE big door per group (not the full chip wall). Every
    # group carries a `primary` with a label + a launchable {intent, slots}, and it opens the
    # group's lead section so the default board is five plain doors.
    m = capability_map()
    lead = {"home": "dashboard", "discover": "matches", "documents": "documents",
            "apply": "campaigns", "prepare": "interview"}
    for g in m["groups"]:
        p = g["primary"]
        assert p["label"] and p["intent"] == "navigate"
        assert p["section"] == lead[g["key"]] == g["sections"][0]
        # The door opens the lead section (the slots name it, even when extra landing hints ride along).
        assert p["slots"].get("section") == lead[g["key"]]
        # The full set is still available for the optional "More" expand — nothing is dropped.
        assert len(g["chips"]) >= 1
    # The résumé door lands in the editor, not a bare section nav.
    docs = next(g for g in m["groups"] if g["key"] == "documents")
    assert docs["primary"]["slots"].get("view") == "editor"


# ---- deterministic matching for the goal-aware path -----------------------
class _Res:
    def __init__(self, job, score):
        self.job = job
        self.score = score
        self.gap_skills = []
        self.matching_skills = []
        self.reasons = [SimpleNamespace(label="skills overlap", detail="", sentiment="positive")]


class _Match:
    def __init__(self, scores):
        self.scores = scores

    def score(self, profile, job):
        return _Res(job, self.scores.get(job.id, 0.0))


def _client():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="map@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "M"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_map_requires_auth():
    _, c = _client()
    assert c.get("/api/v1/assistant/capability-map").status_code == 401


def test_fresh_account_wizard_leads_with_preferences():
    _, c = _client()
    h = _auth(c)
    b = c.get("/api/v1/assistant/capability-map", headers=h).json()
    assert b["wizard"]["next"] == "preferences" and b["wizard"]["complete"] is False
    assert [s["key"] for s in b["wizard"]["steps"]] == [
        "preferences", "resume", "sources", "campaign", "automate"]
    # The fresh-account goal is the preferences blocker → it lives outside the map groups.
    assert b["goal"]["kind"] == "preferences"
    assert all(g["recommended"] is False for g in b["groups"])


def test_wizard_steps_flip_done_as_setup_progresses():
    state, c = _client()
    h = _auth(c)
    uid = state.users.find(email="map@x.com")[0].id
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Backend Engineer"]
    p.skills = ["python"]
    state.profiles.add(p)
    state.resumes.add(Resume(user_id=uid, target_role="Backend Engineer", is_sample=False))
    state.campaigns.create(uid, name="Push", scope=CampaignScope(min_fit=50))
    b = c.get("/api/v1/assistant/capability-map", headers=h).json()
    done = {s["key"]: s["done"] for s in b["wizard"]["steps"]}
    assert done["preferences"] and done["resume"] and done["campaign"]
    assert done["sources"] is False  # no connected source yet
    assert b["wizard"]["next"] == "sources"


def test_map_spotlights_the_section_the_goal_points_at():
    state, c = _client()
    h = _auth(c)
    uid = state.users.find(email="map@x.com")[0].id
    # Past the hard blockers: preferences + a real résumé.
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Backend Engineer"]
    p.skills = ["python"]
    state.profiles.add(p)
    state.resumes.add(Resume(user_id=uid, target_role="Backend Engineer", is_sample=False))
    # An active campaign with an in-scope match waiting → the goal is "add to your campaign".
    state.jobs.add(JobPosting(id="j1", title="Senior Python Engineer", company="Acme",
                              url="https://jobs/j1", is_verified=True, category="Engineering"))
    state.campaigns.matching = _Match({"j1": 92.0})
    camp = state.campaigns.create(uid, name="SWE push",
                                  scope=CampaignScope(min_fit=50, title_keywords=["python"]))
    state.campaigns.sweep(uid)
    b = c.get("/api/v1/assistant/capability-map", headers=h).json()
    assert b["goal"]["kind"] == "campaign"
    assert b["recommended_section"] == "campaigns"
    apply = next(g for g in b["groups"] if g["key"] == "apply")
    assert apply["recommended"] is True
    # A campaigns chip is spotlighted; a prepare-group chip is not.
    assert any(ch["recommended"] for ch in apply["chips"] if ch["section"] == "campaigns")
    prepare = next(g for g in b["groups"] if g["key"] == "prepare")
    assert all(ch["recommended"] is False for ch in prepare["chips"])

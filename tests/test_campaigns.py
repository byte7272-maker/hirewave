"""Campaigns — a curated, goal-oriented application push over the auto-apply machinery.

Covers the engine (scope/suggest/accept/decline/sweep/tailoring/automation) and the API, and
the invariant that matters most: a campaign is a curation + narrative layer — it NEVER submits
on its own. Automation only ever runs through the auto-apply grant, which queues for the user's
per-application approval.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.models import Campaign, CampaignScope, JobPosting, User, UserProfile
from jobsearch.models.campaign import CAMPAIGN_PAUSED


# ---- deterministic matching stub -----------------------------------------
class _Res:
    def __init__(self, job, score, gaps=(), reason="skills overlap"):
        self.job = job
        self.score = score
        self.gap_skills = list(gaps)
        self.matching_skills = []
        self.reasons = [SimpleNamespace(label=reason, detail="", sentiment="positive")] if reason else []


class _Match:
    """Returns a fixed (score, gaps) per job id, so scope/fit is deterministic offline."""
    def __init__(self, scores):
        self.scores = scores  # job_id -> (score, gaps)

    def score(self, profile, job):
        sc, gaps = self.scores.get(job.id, (0.0, ()))
        return _Res(job, sc, gaps)


def _state(**settings) -> AppState:
    return AppState(settings=Settings(**settings), exchanger=MockTokenExchanger())


def _seed(state, uid="u1"):
    state.users.add(User(id=uid, email=f"{uid}@x.com", full_name="Ada"))
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Backend Engineer"]
    p.skills = ["python"]
    state.profiles.add(p)


def _job(state, jid, title, company="Acme", *, verified=True, remote=True, location="Remote",
         category="Engineering"):
    return state.jobs.add(JobPosting(
        id=jid, title=title, company=company, location=location, remote=remote,
        source_platform="indeed", url=f"https://jobs/{jid}", is_verified=verified,
        category=category,
    ))


def _camp(state, uid="u1", **scope):
    return state.campaigns.create(uid, name="SWE push", goal="remote senior",
                                  scope=CampaignScope(**scope))


# ---- scope + suggestions --------------------------------------------------
def test_suggest_returns_in_scope_jobs_ranked_with_tailor_flag():
    state = _state()
    _seed(state)
    _job(state, "j1", "Senior Python Engineer")
    _job(state, "j2", "Python Developer")
    _job(state, "j3", "Junior Python")        # below min_fit → excluded
    state.campaigns.matching = _Match({
        "j1": (92.0, ["kubernetes"]),  # strong + gap → tailor advantageous
        "j2": (74.0, []),              # good, no gap → no tailor
        "j3": (40.0, []),
    })
    camp = _camp(state, min_fit=60, title_keywords=["python"])
    sugg = state.campaigns.suggest(camp, limit=10)
    assert [s.job_id for s in sugg] == ["j1", "j2"]          # ranked desc, below-min dropped
    assert sugg[0].verdict == "strong" and sugg[0].tailor is True
    assert "kubernetes" in sugg[0].tailor_reason
    assert sugg[1].tailor is False


def test_suggest_excludes_worklist_declined_and_applied():
    state = _state()
    _seed(state)
    for j in ("j1", "j2", "j3"):
        _job(state, j, f"Python {j}")
    state.campaigns.matching = _Match({"j1": (90.0, ()), "j2": (85.0, ()), "j3": (80.0, ())})
    camp = _camp(state, min_fit=50)
    camp = state.campaigns.accept(camp, ["j1"])       # on the worklist
    camp = state.campaigns.decline(camp, ["j2"])      # declined
    sugg = state.campaigns.suggest(camp, limit=10)
    assert [s.job_id for s in sugg] == ["j3"]


# ---- accept / decline -----------------------------------------------------
def test_accept_adds_to_worklist_and_clears_suggestion_queue():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    state.campaigns.matching = _Match({"j1": (88.0, ())})
    camp = _camp(state, min_fit=50)
    camp.suggested_job_ids = ["j1"]
    state.campaigns.campaigns.add(camp)
    camp = state.campaigns.accept(camp, ["j1"])
    assert camp.job_ids == ["j1"] and camp.suggested_job_ids == []


def test_decline_is_never_re_suggested_by_the_sweep():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    state.campaigns.matching = _Match({"j1": (88.0, ())})
    camp = _camp(state, min_fit=50)
    camp = state.campaigns.decline(camp, ["j1"])
    assert state.campaigns.sweep("u1") == {}            # nothing new to announce
    camp = state.campaigns.get(camp.id, "u1")
    assert camp.suggested_job_ids == []


# ---- the reaping sweep ----------------------------------------------------
def test_sweep_announces_new_in_scope_matches_and_is_idempotent():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    _job(state, "j2", "Python Two")
    state.campaigns.matching = _Match({"j1": (90.0, ()), "j2": (82.0, ())})
    camp = _camp(state, min_fit=50, title_keywords=["python"])
    found = state.campaigns.sweep("u1")
    assert found == {camp.id: 2}
    camp = state.campaigns.get(camp.id, "u1")
    assert set(camp.suggested_job_ids) == {"j1", "j2"} and camp.last_swept_at is not None
    # A notification was raised asking to add them.
    notes = [n for n in state.notifications.find(user_id="u1") if "campaign" in n.message.lower()]
    assert notes and "add" in notes[0].message.lower()
    # Second sweep finds nothing new (already suggested).
    assert state.campaigns.sweep("u1") == {}


def test_sweep_skips_paused_campaigns():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    state.campaigns.matching = _Match({"j1": (90.0, ())})
    camp = _camp(state, min_fit=50)
    state.campaigns.set_status(camp.id, "u1", CAMPAIGN_PAUSED)
    assert state.campaigns.sweep("u1") == {}


# ---- automation: campaign owns a grant, never submits on its own ----------
def test_auto_apply_creates_a_worklist_bound_grant_and_syncs():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    _job(state, "j2", "Python Two")
    state.campaigns.matching = _Match({"j1": (90.0, ()), "j2": (85.0, ())})
    camp = _camp(state, min_fit=50)
    camp = state.campaigns.accept(camp, ["j1"])
    camp = state.campaigns.set_auto_apply(camp, True, max_submits=5, daily_cap=3)
    assert camp.auto_apply and camp.grant_id
    grant = state.auto_apply.get_grant(camp.grant_id, "u1")
    assert grant.scope == "jobs" and grant.job_ids == ["j1"]   # bound to the worklist
    assert grant.max_submits == 5 and grant.daily_cap == 3
    # Adding to the worklist syncs the grant.
    camp = state.campaigns.accept(camp, ["j2"])
    grant = state.auto_apply.get_grant(camp.grant_id, "u1")
    assert grant.job_ids == ["j1", "j2"]
    # Turning automation off pauses (keeps) the grant.
    camp = state.campaigns.set_auto_apply(camp, False)
    assert camp.auto_apply is False
    assert state.auto_apply.get_grant(camp.grant_id, "u1").status == "paused"


def test_run_dry_previews_without_submitting():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    state.campaigns.matching = _Match({"j1": (90.0, ())})
    camp = _camp(state, min_fit=50)
    camp = state.campaigns.accept(camp, ["j1"])
    camp = state.campaigns.set_auto_apply(camp, True)
    res = state.campaigns.run(camp, dry_run=True)
    assert res is not None and res.dry_run is True
    # Dry run proposes, submits nothing, and records no application.
    assert res.submitted == 0
    assert not state.applications.find(user_id="u1")


def test_run_without_automation_is_none():
    state = _state()
    _seed(state)
    camp = _camp(state, min_fit=50)
    assert state.campaigns.run(camp) is None


# ---- tailoring advice -----------------------------------------------------
def test_tailoring_advice_flags_only_worthwhile_gaps():
    state = _state()
    _seed(state)
    _job(state, "j1", "Python One")
    _job(state, "j2", "Python Two")
    state.campaigns.matching = _Match({"j1": (88.0, ["kubernetes", "terraform"]), "j2": (90.0, [])})
    camp = _camp(state, min_fit=50)
    camp = state.campaigns.accept(camp, ["j1", "j2"])
    advice = state.campaigns.tailoring_advice(camp)
    assert [a["job_id"] for a in advice] == ["j1"]      # only the one with a real gap
    assert "kubernetes" in advice[0]["gaps"]


# ---- API + ownership ------------------------------------------------------
def _client():
    state = _state()
    return state, TestClient(create_app(state=state))


def _auth(c, email="camp@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "C"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_api_create_list_and_owner_scoped():
    state, c = _client()
    h = _auth(c)
    r = c.post("/api/v1/campaigns", headers=h, json={"name": "Push", "scope": {"min_fit": 50}})
    assert r.status_code == 201
    cid = r.json()["id"]
    assert c.get("/api/v1/campaigns", headers=h).status_code == 200
    # A different user can't see or fetch it.
    h2 = _auth(c, email="other@x.com")
    assert c.get(f"/api/v1/campaigns/{cid}", headers=h2).status_code == 404
    assert c.get("/api/v1/campaigns", headers=h2).json() == []


def test_api_requires_auth():
    _, c = _client()
    assert c.get("/api/v1/campaigns").status_code == 401


def test_scope_options_lists_grounded_dropdowns_and_suggests_from_preferences():
    state, c = _client()
    h = _auth(c, email="opt@x.com")
    uid = state.users.find(email="opt@x.com")[0].id
    # Give the user saved preferences + a spread of matches to populate the dropdowns.
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Staff Engineer"]
    p.preferences.target_locations = ["Austin, TX"]
    p.preferences.job_categories = ["Engineering"]
    p.preferences.remote_ok = True
    state.profiles.add(p)
    _job(state, "j1", "Senior Python Engineer", location="Remote", category="Engineering")
    _job(state, "j2", "Backend Engineer", location="Remote", category="Engineering")
    _job(state, "j3", "Data Analyst", location="New York, NY", category="Data")

    b = c.get("/api/v1/campaigns/scope-options", headers=h).json()
    # Dropdown options are grounded in real matches, ranked by frequency, with counts.
    locs = {o["value"]: o["count"] for o in b["options"]["locations"]}
    assert locs.get("Remote") == 2 and "New York, NY" in locs
    assert "Austin, TX" in locs            # a saved preference always appears as an option
    cats = {o["value"] for o in b["options"]["categories"]}
    assert {"Engineering", "Data"} <= cats
    assert any(o["value"] == "Senior Python Engineer" for o in b["options"]["roles"])
    # The form arrives pre-filled from what we know about the user.
    sug = b["suggested"]
    assert sug["scope"]["title_keywords"] == ["Staff Engineer"]       # preference-sourced
    assert sug["scope"]["locations"] == ["Austin, TX"]
    assert sug["scope"]["remote"] is True
    assert sug["name"] and sug["goal"]
    assert b["basis"]["source"] == "preferences"


def test_campaign_wizard_is_prefilled_and_offers_grounded_options():
    state, c = _client()
    h = _auth(c, email="wiz@x.com")
    uid = state.users.find(email="wiz@x.com")[0].id
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Director"]
    p.preferences.target_locations = ["Remote"]
    state.profiles.add(p)
    _job(state, "j1", "Director of IT", location="Remote", category="Engineering")

    b = c.get("/api/v1/campaigns/wizard", headers=h).json()
    assert [s["key"] for s in b["steps"]] == ["name", "targets", "automation", "review"]
    # Prefilled from what we know about the user.
    assert b["prefill"]["scope"]["title_keywords"] == ["Director"]
    name_field = b["steps"][0]["fields"][0]
    assert name_field["name"] == "name" and name_field["value"]           # a suggested name
    # Targets fields bind to the grounded option lists + carry prefilled values.
    roles_field = next(f for f in b["steps"][1]["fields"] if f["name"] == "title_keywords")
    assert roles_field["options_key"] == "roles" and roles_field["value"] == ["Director"]
    assert any(o["value"] == "Director of IT" for o in b["options"]["roles"])
    # Automation step reassures + is gated; review step creates.
    assert "without you" in b["steps"][2]["note"]
    assert b["steps"][3]["primary"]["action"] == "create"
    assert b["submit"]["method"] == "POST" and b["submit"]["path"].endswith("/campaigns")
    assert b["submit"]["then_walkthrough"] is True


def test_campaign_walkthrough_engine_leads_to_the_first_thing_needing_the_user():
    from jobsearch.engines.assistant.campaign_walk import CampaignWalkState, walk_campaign

    # Fresh campaign: matches found, nothing added yet, auto-apply off → the walk should lead to
    # "pick your matches" (the first step that needs the user), not the intro.
    out = walk_campaign(CampaignWalkState(
        name="Director push", roles=["Director"], locations=["Remote"], min_fit=70,
        suggested=5, worklist=0, tailor_recommended=0, auto_apply=False))
    keys = [s["key"] for s in out["steps"]]
    assert keys == ["scope", "suggestions", "automation", "track"]  # no tailor step (0 to tailor)
    assert out["steps"][out["current"]]["key"] == "suggestions"
    assert "5 matches" in out["steps"][1]["say"] and out["steps"][1]["done"] is False
    # Scope is spoken in plain language from the real targets.
    assert "Director roles" in out["steps"][0]["say"] and "70%+ fit" in out["steps"][0]["say"]


def test_campaign_walkthrough_adds_tailor_step_and_respects_done_state():
    from jobsearch.engines.assistant.campaign_walk import CampaignWalkState, walk_campaign

    out = walk_campaign(CampaignWalkState(
        name="C", roles=["Engineer"], worklist=4, suggested=0,
        tailor_recommended=2, auto_apply=True))
    keys = [s["key"] for s in out["steps"]]
    assert keys == ["scope", "worklist", "tailor", "automation", "track"]
    # Worklist + automation are satisfied; tailoring is the one thing still open.
    assert out["steps"][out["current"]]["key"] == "tailor"
    assert dict(zip(keys, [s["done"] for s in out["steps"]]))["automation"] is True
    assert "2 of these" in out["steps"][2]["say"]


def test_campaign_walkthrough_endpoint_narrates_real_state():
    state, c = _client()
    h = _auth(c, email="walk@x.com")
    uid = state.users.find(email="walk@x.com")[0].id
    p = UserProfile(user_id=uid)
    p.skills = ["python"]                 # non-empty context so matches can be scored
    state.profiles.add(p)
    for j in ("j1", "j2"):
        _job(state, j, f"Senior Engineer {j}")
    state.campaigns.matching = _Match({"j1": (90.0, ()), "j2": (85.0, ())})
    cid = c.post("/api/v1/campaigns", headers=h,
                 json={"name": "Eng push", "scope": {"min_fit": 50, "title_keywords": ["engineer"]}}).json()["id"]
    b = c.get(f"/api/v1/campaigns/{cid}/walkthrough", headers=h).json()
    assert b["campaign_id"] == cid and b["count"] >= 4
    assert b["steps"][0]["key"] == "scope"
    # Matches exist but none added yet → the walk points at adding them.
    assert b["steps"][b["current"]]["key"] == "suggestions"
    # Owner-scoped like the rest.
    h2 = _auth(c, email="nope@x.com")
    assert c.get(f"/api/v1/campaigns/{cid}/walkthrough", headers=h2).status_code == 404


def test_scope_options_suggests_from_the_most_recent_campaign():
    state, c = _client()
    h = _auth(c, email="prev@x.com")
    uid = state.users.find(email="prev@x.com")[0].id
    state.profiles.add(UserProfile(user_id=uid))
    _camp(state, uid=uid, min_fit=80, title_keywords=["director"], locations=["Remote"])
    b = c.get("/api/v1/campaigns/scope-options", headers=h).json()
    assert b["basis"]["from_previous_campaign"] is True
    assert b["suggested"]["scope"]["title_keywords"] == ["director"]
    assert b["suggested"]["scope"]["min_fit"] == 80


# ---- NLU: the assistant understands campaign asks -------------------------
def test_campaign_intents_are_understood():
    from jobsearch.engines.assistant.intent import interpret
    # "start a campaign" now INITIATES one (create-freely) rather than only walking into the UI.
    start = interpret("start a campaign")
    assert start.intent == "create_campaign"
    nav = interpret("take me to my campaign")
    assert nav.intent == "navigate" and nav.slots.get("section") == "campaigns"


# ---- the campaign surfaces in /next-step ---------------------------------
def _profile_for(state, email):
    """Seed a user past the Daily Briefing's hard blockers (preferences + a real résumé), so the
    campaign nudge is free to surface as the next move."""
    from jobsearch.models import Resume
    uid = state.users.find(email=email)[0].id
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Backend Engineer"]
    p.skills = ["python"]
    state.profiles.add(p)
    state.resumes.add(Resume(user_id=uid, target_role="Backend Engineer", is_sample=False))
    return uid


def test_next_step_surfaces_waiting_campaign_matches():
    state, c = _client()
    h = _auth(c, email="ns@x.com")
    uid = _profile_for(state, "ns@x.com")
    _job(state, "j1", "Senior Python Engineer")
    _job(state, "j2", "Python Platform Engineer")
    state.campaigns.matching = _Match({"j1": (90.0, ()), "j2": (84.0, ())})
    camp = state.campaigns.create(uid, name="SWE push", scope=CampaignScope(
        min_fit=50, title_keywords=["python"]))
    # The reaping sweep announced two in-scope matches.
    state.campaigns.sweep(uid)
    b = c.get("/api/v1/assistant/next-step", headers=h).json()
    assert b["kind"] == "campaign"
    assert "SWE push" in b["reply"] and "add" in b["reply"].lower()
    assert b["action"] == {"intent": "navigate", "slots": {"section": "campaigns"}}
    # And "what should I do next?" speaks the same campaign move.
    r = c.post("/api/v1/assistant/interpret", headers=h,
               json={"transcript": "what should I do next?"}).json()
    assert "SWE push" in r["reply"] and r.get("offer", {}).get("on_yes", {}).get("intent") == "navigate"


def test_hard_blocker_still_leads_over_a_campaign():
    # A brand-new account (no preferences) with a campaign that has waiting matches: the
    # preferences blocker must still lead — the campaign nudge never jumps a hard gate.
    state, c = _client()
    h = _auth(c, email="blk@x.com")
    uid = state.users.find(email="blk@x.com")[0].id  # NB: no profile/preferences set
    _job(state, "j1", "Senior Python Engineer")
    state.campaigns.matching = _Match({"j1": (95.0, ())})
    camp = state.campaigns.create(uid, name="Push", scope=CampaignScope(min_fit=50))
    camp.suggested_job_ids = ["j1"]
    state.campaigns.campaigns.add(camp)
    b = c.get("/api/v1/assistant/next-step", headers=h).json()
    assert b["kind"] == "preferences" and b["is_blocker"] is True


def test_api_accept_and_auto_apply_flow():
    state, c = _client()
    h = _auth(c)
    # Seed a scorable profile + a job for THIS user, with a deterministic matcher.
    uid = state.users.find(email="camp@x.com")[0].id
    p = UserProfile(user_id=uid)
    p.preferences.target_roles = ["Backend Engineer"]
    p.skills = ["python"]
    state.profiles.add(p)
    _job(state, "j1", "Senior Python Engineer")
    state.campaigns.matching = _Match({"j1": (90.0, ())})
    cid = c.post("/api/v1/campaigns", headers=h, json={"scope": {"min_fit": 50}}).json()["id"]
    sugg = c.get(f"/api/v1/campaigns/{cid}/suggestions", headers=h).json()
    assert [s["job_id"] for s in sugg] == ["j1"]
    out = c.post(f"/api/v1/campaigns/{cid}/accept", headers=h, json={"job_ids": ["j1"]}).json()
    assert out["worklist"] == 1
    on = c.post(f"/api/v1/campaigns/{cid}/auto-apply", headers=h,
                json={"on": True, "max_submits": 4}).json()
    assert on["auto_apply"] is True and on["grant_id"]
    # Dry run previews; nothing submitted.
    run = c.post(f"/api/v1/campaigns/{cid}/run?dry_run=true", headers=h).json()
    assert run["dry_run"] is True and run["submitted"] == 0


# ---- résumé version plan + applied-version tracking -----------------------
from jobsearch.models import Application, Resume  # noqa: E402
from jobsearch.models.document import DocumentVersion  # noqa: E402


def _resume_with_versions(state, uid="u1"):
    r = Resume(user_id=uid, rendered_text="Base résumé")
    r.versions = [
        DocumentVersion(version=1, label="Backend v1", content="Experienced with Python and SQL.",
                        job_posting_id="jA", job_category="Engineering", job_title="Backend Engineer"),
        DocumentVersion(version=2, label="Data v2", content="Python, SQL, Spark and Airflow pipelines.",
                        job_posting_id="jD", job_category="Data", job_title="Data Engineer"),
    ]
    r.active_version = 2
    return state.resumes.add(r)


def _job_req(state, jid, title, reqs, category="Engineering"):
    j = _job(state, jid, title, category=category)
    j.requirements = list(reqs)
    return state.jobs.add(j)


def test_version_plan_recommends_reuse_tailor_and_as_is():
    state = _state()
    _seed(state)
    r = _resume_with_versions(state)
    _job_req(state, "jA", "Backend Engineer", ["Python", "SQL"])     # v1 covers both -> reuse
    # distinct category so neither saved version is a category match either -> genuine tailor case
    _job_req(state, "jB", "ML Engineer", ["PyTorch", "CUDA"], category="Research")
    state.campaigns.matching = _Match({"jA": (90.0, ()), "jB": (88.0, ["PyTorch"])})
    camp = state.campaigns.accept(_camp(state, min_fit=50), ["jA", "jB"])
    plan = {p.job_id: p for p in state.campaigns.version_plan(camp, resume=r)}
    assert plan["jA"].action == "reuse" and plan["jA"].best_version == 1
    assert "Python" in plan["jA"].covered and "SQL" in plan["jA"].covered
    assert plan["jB"].action == "tailor"
    assert "PyTorch" in (plan["jB"].missing + plan["jB"].gaps)


def test_version_plan_shows_the_version_already_applied_and_rolls_up():
    state = _state()
    _seed(state)
    r = _resume_with_versions(state)
    _job_req(state, "jA", "Backend Engineer", ["Python"])
    state.campaigns.matching = _Match({"jA": (90.0, ())})
    state.applications.add(
        Application(user_id="u1", job_posting_id="jA", resume_id=r.id, resume_version=2))
    camp = state.campaigns.accept(_camp(state, min_fit=50), ["jA"])
    p = state.campaigns.version_plan(camp, resume=r)[0]
    assert p.action == "applied" and p.applied_version == 2
    assert "version 2" in p.recommendation
    # "which campaign jobs did version N go out to"
    assert state.campaigns.applied_versions(camp, resume=r) == {2: ["jA"]}


def test_version_plan_endpoint_returns_items_and_rollup():
    state, c = _client()
    h = _auth(c)
    uid = c.get("/api/v1/users/me", headers=h).json()["id"]
    r = Resume(user_id=uid, rendered_text="Base")
    r.versions = [DocumentVersion(version=1, label="Backend v1", content="Python and SQL experience",
                                  job_posting_id="jA", job_category="Engineering", job_title="Backend")]
    r.active_version = 1
    state.resumes.add(r)
    _job_req(state, "jA", "Backend Engineer", ["Python", "SQL"])
    state.campaigns.matching = _Match({"jA": (90.0, ())})
    cid = c.post("/api/v1/campaigns", headers=h, json={"scope": {"min_fit": 50}}).json()["id"]
    c.post(f"/api/v1/campaigns/{cid}/accept", headers=h, json={"job_ids": ["jA"]})
    resp = c.get(f"/api/v1/campaigns/{cid}/version-plan", headers=h)
    assert resp.status_code == 200
    body = resp.json()
    assert body["resume_id"] == r.id
    item = body["items"][0]
    assert item["job_id"] == "jA" and item["action"] == "reuse" and item["best_version"] == 1


def test_version_plan_endpoint_rejects_another_users_resume():
    state, c = _client()
    h = _auth(c)
    h2 = _auth(c, email="intruder@x.com")
    uid2 = c.get("/api/v1/users/me", headers=h2).json()["id"]
    other = state.resumes.add(Resume(user_id=uid2, rendered_text="theirs"))
    cid = c.post("/api/v1/campaigns", headers=h, json={"scope": {"min_fit": 50}}).json()["id"]
    assert c.get(f"/api/v1/campaigns/{cid}/version-plan?resume_id={other.id}",
                 headers=h).status_code == 404

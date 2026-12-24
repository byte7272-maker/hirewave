"""Feature discovery — proactively surface a relevant, undiscovered capability.

The engine ranks campaigns / tailoring / employer-research / the what-I-can-do tour and
emits a nudge ONLY when the feature is both relevant and unused (self-silencing), the
session scan folds the top nudge into the landing brief, and GET /assistant/discover
serves the ranked list for a dedicated Discover surface.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.assistant import discovery as disco
from jobsearch.engines.assistant import session_scan as ss
from jobsearch.engines.integration import MockTokenExchanger


# ---- the pure engine -------------------------------------------------------
def test_new_user_is_offered_the_tour():
    # No activity, nothing set up → the single most useful thing is "here's what I can do".
    nudges = disco.discover(activity_total=0)
    tour = [n for n in nudges if n["feature"] == "capability_tour"]
    assert tour, "a brand-new user should be offered the capability tour"
    assert tour[0]["action"] == {"intent": "what_can_i_do", "slots": {}}
    assert tour[0]["lead"] and tour[0]["cta"]


def test_activated_user_is_never_nagged():
    # Runs a campaign, has tailored and researched, and is well past new — nothing to surface.
    nudges = disco.discover(
        strong_matches=8, total_matches=20, has_resume=True, has_active_campaign=True,
        tailored_count=5, researched_count=3, web_research_on=True,
        top_company="Acme", top_title="Staff Engineer", activity_total=40,
    )
    assert nudges == []


def test_campaign_nudge_fires_on_a_pool_of_matches_with_no_campaign():
    nudges = disco.discover(strong_matches=4, total_matches=12, has_active_campaign=False,
                            has_resume=True, tailored_count=2, researched_count=2,
                            activity_total=30)
    camp = next(n for n in nudges if n["feature"] == "campaign")
    assert camp["action"] == {"intent": "start_playbook", "slots": {"playbook": "campaign"}}
    assert "4 strong" in camp["message"]
    # An active campaign removes it.
    assert not [n for n in disco.discover(strong_matches=4, total_matches=12,
                                          has_active_campaign=True, activity_total=30)
                if n["feature"] == "campaign"]


def test_tailor_nudge_only_when_resume_exists_and_never_tailored():
    on = disco.discover(strong_matches=2, has_resume=True, tailored_count=0,
                        top_title="Data Analyst", activity_total=30)
    t = next(n for n in on if n["feature"] == "tailor")
    assert t["action"]["slots"] == {"playbook": "tailor"} and "Data Analyst" in t["message"]
    # Already tailored → gone; and no résumé → gone.
    assert not [n for n in disco.discover(strong_matches=2, has_resume=True, tailored_count=1,
                                          activity_total=30) if n["feature"] == "tailor"]
    assert not [n for n in disco.discover(strong_matches=2, has_resume=False, tailored_count=0,
                                          activity_total=30) if n["feature"] == "tailor"]


def test_research_nudge_carries_the_top_company_and_needs_a_company():
    on = disco.discover(strong_matches=1, top_company="Acme Corp", researched_count=0,
                        activity_total=30)
    r = next(n for n in on if n["feature"] == "research_company")
    assert r["action"] == {"intent": "research_company", "slots": {"company": "Acme Corp"}}
    assert "Acme Corp" in r["message"]
    # No company to look into, or already researched → nothing.
    assert not [n for n in disco.discover(strong_matches=1, top_company="", researched_count=0,
                                          activity_total=30) if n["feature"] == "research_company"]
    assert not [n for n in disco.discover(strong_matches=1, top_company="Acme", researched_count=1,
                                          activity_total=30) if n["feature"] == "research_company"]


def test_ranking_and_cap_put_the_most_valuable_first():
    nudges = disco.discover(strong_matches=4, total_matches=12, has_resume=True,
                            has_active_campaign=False, tailored_count=0, researched_count=0,
                            top_company="Acme", top_title="SRE", activity_total=30)
    feats = [n["feature"] for n in nudges]
    assert feats == ["campaign", "tailor", "research_company"]
    assert disco.top(nudges)["feature"] == "campaign"
    # The cap is honored.
    assert [n["feature"] for n in disco.discover(
        strong_matches=4, total_matches=12, has_resume=True, has_active_campaign=False,
        tailored_count=0, researched_count=0, top_company="Acme", activity_total=30,
        limit=1)] == ["campaign"]


def test_every_nudge_is_launchable_and_self_describing():
    nudges = disco.discover(strong_matches=4, total_matches=12, has_resume=True,
                            tailored_count=0, researched_count=0, top_company="Acme",
                            activity_total=0)
    assert nudges
    for n in nudges:
        assert n["feature"] and n["title"] and n["message"] and n["cta"] and n["lead"]
        assert n["action"].get("intent") and isinstance(n["action"].get("slots"), dict)


# ---- session-scan integration ---------------------------------------------
def _nudge():
    return disco.discover(activity_total=0)[:1]


def test_scan_folds_discovery_between_reportables_and_activity():
    reportables = [{"severity": "medium", "title": "Dated figures to refresh",
                    "message": "2 bullets have figures tied to a past period",
                    "action": {"intent": "refresh_metric", "slots": {}}}]
    brief = ss.scan(reportables=reportables, discoveries=_nudge())
    kinds = [i["kind"] for i in brief["items"]]
    assert kinds == ["reportable", "discovery"]  # reportable leads, discovery follows
    assert brief["has_discovery"] is True
    disc = brief["items"][1]
    assert disc["feature"] == "capability_tour" and disc["action"]["intent"] == "what_can_i_do"
    # The discovery's compact lead (a question) closes the spoken brief, cleanly punctuated.
    assert "what i can do" in brief["speak"].lower()
    assert brief["speak"].endswith("?") and "?." not in brief["speak"]


def test_scan_without_discoveries_is_unchanged():
    brief = ss.scan()
    assert brief["has_discovery"] is False
    assert brief["speak"] == "Welcome back — you're all caught up."


# ---- the endpoints ---------------------------------------------------------
def _client():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="disco@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "D"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_discover_requires_auth():
    _, c = _client()
    assert c.get("/api/v1/assistant/discover").status_code == 401


def test_discover_offers_the_tour_to_a_fresh_account():
    _, c = _client()
    h = _auth(c)
    b = c.get("/api/v1/assistant/discover", headers=h).json()
    feats = [n["feature"] for n in b["nudges"]]
    assert "capability_tour" in feats  # new account, nothing done yet
    assert b["signals"]["activity_total"] == 0 and b["signals"]["has_active_campaign"] is False


def test_discover_signals_reflect_durable_tailored_and_logged_research():
    # The tailor/research nudges self-silence off durable state + the activity log — not a
    # brittle single code path. A saved `tailored` résumé version and a logged research event
    # both show up in the signals, so an active user won't be nudged toward what they've used.
    state, c = _client()
    h = _auth(c, email="sig@x.com")
    uid = state.users.find(email="sig@x.com")[0].id
    from jobsearch.models import Resume
    from jobsearch.models.document import DocumentVersion

    state.resumes.add(Resume(user_id=uid, is_sample=False,
                             versions=[DocumentVersion(version=1, source="tailored", content="x")]))
    state.log_activity(uid, "reviewed", "job", subject_label="Acme", topic="research")
    sig = c.get("/api/v1/assistant/discover", headers=h).json()["signals"]
    assert sig["has_resume"] is True
    assert sig["tailored_count"] >= 1
    assert sig["researched_count"] >= 1


def test_session_scan_surfaces_a_discovery_for_a_fresh_account():
    _, c = _client()
    h = _auth(c)
    b = c.get("/api/v1/assistant/session-scan?session_id=s1", headers=h).json()
    assert b["has_discovery"] is True
    disc = [i for i in b["items"] if i["kind"] == "discovery"]
    assert disc and disc[0]["feature"] == "capability_tour"
    # Once-per-session: the repeat returns nothing.
    assert c.get("/api/v1/assistant/session-scan?session_id=s1", headers=h).json()["repeat"] is True

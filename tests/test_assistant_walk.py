"""④ — the dynamic 'walk me through my top matches' tour narrates the user's ACTUAL top
matches (role, fit, the thing it lines up on, the gap/caution, freshness, next move), not
the static Matches-page chrome."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.assistant.walk import WalkMatch, walk_matches
from jobsearch.engines.integration import MockTokenExchanger


# --- the narration engine (pure) --------------------------------------------
def _m(**kw) -> WalkMatch:
    base = dict(job_id="j1", title="Data Engineer", company="Acme", score=82, verdict="strong",
                top_reason="your Python and AWS skills", gaps=["Kubernetes"],
                recommendation="apply")
    base.update(kw)
    return WalkMatch(**base)


def test_walk_narrates_each_match_with_fit_reason_and_move():
    out = walk_matches([_m(), _m(job_id="j2", title="IT Director", company="Globex",
                               score=78, verdict="good", recommendation="prep")])
    assert out["count"] == 2
    s0 = out["steps"][0]
    assert "Data Engineer" in s0["say"] and "Acme" in s0["say"]
    assert "82%" in s0["say"] and "strong fit" in s0["say"]
    assert "your Python and AWS skills" in s0["say"]
    assert "The main gap is Kubernetes" in s0["say"]
    # apply → the apply_job playbook, scoped to THIS job
    assert s0["offer"]["on_yes"] == {
        "intent": "start_playbook", "slots": {"playbook": "apply_job", "job_id": "j1"}}
    # prep → tailor
    assert out["steps"][1]["offer"]["on_yes"]["slots"]["playbook"] == "tailor"
    # the walk ends on a concrete decision (the strongest actionable move)
    assert out["outro_offer"] and out["outro_offer"]["on_yes"]["slots"]["job_id"] == "j1"


def test_walk_speaks_caution_and_freshness_caveat():
    out = walk_matches([_m(caution="the pay is below your target", recommendation="prep",
                           freshness_state="aging")])
    say = out["steps"][0]["say"]
    assert "the pay is below your target" in say      # caution beats a bare skill gap
    assert "older posting" in say                     # the aging freshness caveat


def test_walk_verify_pulls_the_posting_and_skip_pushes_nothing():
    v = walk_matches([_m(recommendation="verify")])["steps"][0]
    assert v["offer"]["on_yes"]["intent"] == "get_job_details"
    sk = walk_matches([_m(recommendation="skip")])["steps"][0]
    assert sk["offer"] is None and "set this one aside" in sk["say"]


def test_walk_empty_is_graceful():
    out = walk_matches([])
    assert out["count"] == 0 and out["steps"] == [] and out["outro_offer"] is None


def test_verdict_words_cover_every_fit_band():
    # Regression: the endpoint fills WalkMatch.verdict from scoring.fit_verdict, so every word it
    # can return must be a key in _VERDICT_WORD — otherwise the say drops to a bare "a fit".
    from jobsearch.engines.assistant.walk import _VERDICT_WORD
    from jobsearch.engines.matching.scoring import fit_verdict
    for score in (95, 70, 50, 20):
        word, _ = fit_verdict(score)
        assert word in _VERDICT_WORD, f"{word!r} (score {score}) missing from _VERDICT_WORD"
    # And a solid-band match renders the verdict, not the fallback.
    step = walk_matches([_m(verdict="solid", score=72)])["steps"][0]
    assert "a solid fit at 72%" in step["say"] and step["verdict"] == "solid"


# --- the endpoint (live ranking) --------------------------------------------
def _app():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="walk@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "W"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_walk_endpoint_narrates_real_matches_not_page_chrome():
    _, c = _app()
    h = _auth(c)
    r = c.get("/api/v1/assistant/walk/matches", headers=h)
    assert r.status_code == 200
    b = r.json()
    assert b["count"] >= 1
    s = b["steps"][0]
    assert s["title"] and s["job_id"] and s["say"]
    # the walk speaks the ACTUAL role, never the old static chrome
    assert s["title"] in s["say"]
    assert "ranked best-first" not in s["say"]


def test_walk_endpoint_requires_auth():
    _, c = _app()
    assert c.get("/api/v1/assistant/walk/matches").status_code == 401

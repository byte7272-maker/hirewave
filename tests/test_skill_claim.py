"""Skill attestation + foundational prep — the honest 'claim a skill you hold' loop."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.engines.skill_claim import claimable_skills, skill_talking_points
from jobsearch.models import JobPosting


# --- engine -----------------------------------------------------------------

def test_claimable_skills_are_job_requirements_minus_what_you_have():
    claim = claimable_skills(
        ["Python", "AWS", "Kubernetes", "Agile"], "", evidenced=["Python", "agile"])
    assert claim == ["AWS", "Kubernetes"]            # case-insensitive, order preserved
    assert "Python" not in claim and "Agile" not in claim


def test_claimable_skills_drops_job_titles_and_boilerplate():
    # "IT director" is a verbatim short requirement but a job title, not a skill to attest.
    claim = claimable_skills(
        ["IT director", "Python", "Bachelor's degree required"], "", evidenced=[])
    assert claim == ["Python"]


def test_claimable_skills_fall_back_to_the_description():
    # no parsed requirements → mine the description so there's still something to attest
    claim = claimable_skills([], "We run Python on Kubernetes and Docker.", evidenced=["Python"])
    assert "Kubernetes" in claim and "Docker" in claim and "Python" not in claim


def test_skill_prep_fallback_is_generic_but_claims_nothing():
    prep = skill_talking_points("Kubernetes", role="Platform Lead", llm=None)
    assert prep.grounded is False and prep.skill == "Kubernetes"
    assert len(prep.talking_points) >= 3 and prep.summary and prep.interview_angle
    # it teaches foundations; it must not assert the user did anything specific
    blob = (prep.summary + " " + " ".join(prep.talking_points) + " " + prep.interview_angle).lower()
    assert "kubernetes" in blob


def test_skill_prep_uses_llm_when_available():
    class _LLM:
        def complete(self, prompt, system="", max_tokens=0):
            return ('{"summary":"Container orchestration.","talking_points":["Pods","Services",'
                    '"Deployments","Scaling"],"interview_angle":"Lead with a real rollout."}')

    prep = skill_talking_points("Kubernetes", llm=_LLM())
    assert prep.grounded is True
    assert "Pods" in prep.talking_points and prep.summary == "Container orchestration."


def test_skill_prep_parses_markdown_fenced_json():
    # Real models often wrap the object in a ```json fence — it must still parse (not fall back).
    class _LLM:
        def complete(self, prompt, system="", max_tokens=0):
            return ('```json\n{"summary":"Container orchestration.","talking_points":'
                    '["Pods","Services"],"interview_angle":"Lead with a rollout."}\n```')

    prep = skill_talking_points("Kubernetes", llm=_LLM())
    assert prep.grounded is True and prep.summary == "Container orchestration."
    assert prep.talking_points == ["Pods", "Services"]


def test_skill_prep_salvages_truncated_json():
    # A verbose model can hit the token cap and truncate mid-object (no closing brace) — we salvage
    # the complete fields rather than dropping to the generic scaffold.
    class _LLM:
        def complete(self, prompt, system="", max_tokens=0):
            return ('```json\n{"summary":"Automates container deployment and scaling.",'
                    '"talking_points":["What it is and the problem it solves",'
                    '"Pods, services and deployments","Scaling and self-healing",'
                    '"A rollout you were part')  # cut off mid-string, no closing ] or }

    prep = skill_talking_points("Kubernetes", llm=_LLM())
    assert prep.grounded is True
    assert prep.summary == "Automates container deployment and scaling."
    # the three complete points survive; the truncated fourth is dropped
    assert prep.talking_points == [
        "What it is and the problem it solves",
        "Pods, services and deployments",
        "Scaling and self-healing",
    ]


# --- endpoints --------------------------------------------------------------

def _client_and_headers():
    state = AppState(exchanger=MockTokenExchanger())
    c = TestClient(create_app(state=state))
    c.post("/api/v1/auth/register",
           json={"email": "a@demo.com", "password": "supersecret", "full_name": "A"})
    tok = c.post("/api/v1/auth/login",
                 json={"email": "a@demo.com", "password": "supersecret"}).json()
    return c, {"Authorization": f"Bearer {tok['access_token']}"}, state


def _add_job(state) -> str:
    j = state.jobs.add(JobPosting(
        source_platform="linkedin", title="Platform Engineer", company="Acme",
        description="Python microservices on Kubernetes and AWS, Docker daily.",
        requirements=["Python", "Kubernetes", "AWS", "Docker"], url="https://example.com/j1"))
    return j.id


def test_attest_then_claimable_shrinks():
    c, h, state = _client_and_headers()
    c.put("/api/v1/users/me", headers=h, json={"skills": ["Python"]})
    job_id = _add_job(state)

    first = c.get(f"/api/v1/users/me/claimable-skills?job_id={job_id}", headers=h).json()
    assert "Kubernetes" in first["claimable"] and "AWS" in first["claimable"]
    assert "Python" not in first["claimable"]        # already have it

    # attest two of them — they move out of "claimable" and into the profile
    out = c.post("/api/v1/users/me/skills/attest", headers=h,
                 json={"skills": ["Kubernetes", "AWS"]})
    assert out.status_code == 200 and set(["Kubernetes", "AWS"]) <= set(out.json()["skills"])

    second = c.get(f"/api/v1/users/me/claimable-skills?job_id={job_id}", headers=h).json()
    assert "Kubernetes" not in second["claimable"] and "AWS" not in second["claimable"]
    assert "Docker" in second["claimable"]           # the one not yet attested


def test_claimable_skills_unknown_job_404():
    c, h, _state = _client_and_headers()
    assert c.get("/api/v1/users/me/claimable-skills?job_id=job_nope", headers=h).status_code == 404


def test_skill_prep_endpoint_returns_talking_points():
    c, h, _state = _client_and_headers()
    out = c.post("/api/v1/users/me/skill-prep", headers=h, json={"skill": "Kubernetes"})
    assert out.status_code == 200
    body = out.json()
    assert body["skill"] == "Kubernetes" and body["talking_points"]
    assert set(body) >= {"skill", "summary", "talking_points", "interview_angle", "grounded"}


def test_skill_prep_requires_a_skill():
    c, h, _state = _client_and_headers()
    assert c.post("/api/v1/users/me/skill-prep", headers=h, json={"skill": " "}).status_code == 400

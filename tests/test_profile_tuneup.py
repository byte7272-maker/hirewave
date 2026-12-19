"""Profile skills tune-up — copy/paste-ready skills/headline/About, honesty-gated."""

from __future__ import annotations

from jobsearch.engines.profile_tuneup import SkillsTuneup, skills_tuneup
from jobsearch.models.user import JobPreferences, UserProfile, WorkExperience


def _profile(**kw):
    kw.setdefault("preferences", JobPreferences(target_roles=["Backend Engineer"]))
    return UserProfile(user_id="u1", **kw)


# --- the engine (pure, no LLM) ----------------------------------------------

def test_lists_only_evidenced_skills_and_orders_by_demand():
    prof = _profile(skills=["Python", "Flask", "Teamwork"])
    resume = "Built services in Python and Kubernetes; led Docker rollouts."
    demand = {"Kubernetes": 5, "Python": 3, "Docker": 2, "Go": 9}  # Go is high demand but not theirs
    t = skills_tuneup(prof, resume, demand)
    # evidenced = profile skills + résumé-mined (Kubernetes, Docker); Go is NOT listed (no evidence)
    assert "Go" not in t.skills_to_list
    assert {"Python", "Kubernetes", "Docker", "Flask", "Teamwork"} <= set(t.skills_to_list)
    # ordered by demand: Kubernetes(5) before Python(3) before Docker(2) before the zero-demand ones
    assert t.skills_to_list.index("Kubernetes") < t.skills_to_list.index("Python") < t.skills_to_list.index("Docker")
    assert t.skills_line.startswith("Kubernetes, Python, Docker")


def test_gaps_are_separated_and_never_in_the_paste_line():
    prof = _profile(skills=["Python"])
    demand = {"Go": 9, "Rust": 4, "Python": 2}
    t = skills_tuneup(prof, "", demand)
    assert t.gaps_to_develop == ["Go", "Rust"]          # in-demand, no evidence, ranked by demand
    for gap in t.gaps_to_develop:
        assert gap not in t.skills_to_list
        assert gap.lower() not in t.skills_line.lower()


def test_gaps_respect_seniority_for_leadership_roles():
    # A director's matches surface IC coding skills (React/Docker/SQL) plus
    # level-appropriate ones (AWS/Agile). The hands-on ones aren't credible things
    # for a director to "build toward", so they drop out of gaps; the rest stay.
    prof = _profile(skills=["Budget Management"])
    demand = {"React": 9, "Docker": 8, "SQL": 7, "AWS": 6, "Agile": 5}
    t = skills_tuneup(prof, "", demand, target_role="Senior Director, Implementation Services")
    assert "React" not in t.gaps_to_develop and "Docker" not in t.gaps_to_develop
    assert "SQL" not in t.gaps_to_develop
    assert "AWS" in t.gaps_to_develop and "Agile" in t.gaps_to_develop   # strategy/process survive


def test_leadership_detected_from_current_title_not_just_target_role():
    # Even with an IC-sounding target role, a director job history gates gaps.
    prof = _profile(
        skills=["Budget Management"],
        work_experience=[WorkExperience(company="Acme", title="VP of Engineering", end="")],
    )
    t = skills_tuneup(prof, "", {"React": 9, "Agile": 5}, target_role="Engineer")
    assert "React" not in t.gaps_to_develop and "Agile" in t.gaps_to_develop


def test_individual_contributors_keep_hands_on_gaps():
    # An IC legitimately up-skills into React/Docker — their gaps are untouched.
    prof = _profile(skills=["Python"])  # target role "Backend Engineer" (not leadership)
    t = skills_tuneup(prof, "", {"React": 9, "Docker": 8})
    assert "React" in t.gaps_to_develop and "Docker" in t.gaps_to_develop


def test_gaps_exclude_non_skills_job_titles_and_boilerplate():
    # A demand list can carry job titles / requirement sentences; those must never
    # be surfaced as "skills worth building" — only concrete recognised skills are.
    prof = _profile(skills=["Python"])
    demand = {"IT Director": 9, "software engineer": 8, "Bachelor's degree required": 7,
              "Kubernetes": 6, "Agile": 5}
    t = skills_tuneup(prof, "", demand)
    assert t.gaps_to_develop == ["Kubernetes", "Agile"]   # titles/boilerplate dropped


def test_suggested_additions_are_evidenced_but_unlisted():
    prof = _profile(skills=["Python"])
    resume = "Shipped on Kubernetes and Terraform."
    t = skills_tuneup(prof, resume, {"Kubernetes": 3})
    # mined-from-résumé skills the user hasn't listed on their profile yet
    assert "Kubernetes" in t.suggested_additions and "Terraform" in t.suggested_additions
    assert "Python" not in t.suggested_additions        # already listed


def test_lead_with_only_in_demand_evidenced_skills():
    prof = _profile(skills=["Python", "Flask"])
    t = skills_tuneup(prof, "", {"Python": 4})
    assert t.lead_with == ["Python"]                    # Flask has no demand → not a lead
    # no demand at all → no leads, and an honest demand_source
    t2 = skills_tuneup(prof, "", {})
    assert t2.lead_with == [] and "no matches" in t2.demand_source


def test_headline_and_about_fallback_without_llm():
    prof = _profile(skills=["Python"], summary="Backend engineer who ships reliable services.",
                    work_experience=[WorkExperience(company="Acme", title="Senior Engineer", end="")])
    t = skills_tuneup(prof, "", {"Python": 2}, llm=None)
    assert "Senior Engineer" in t.headline               # deterministic headline from current title
    assert t.about == "Backend engineer who ships reliable services."   # honest fallback = own summary


def test_llm_headline_is_used_when_available():
    class _LLM:
        def complete(self, prompt, system="", max_tokens=0):
            return '"Senior Backend Engineer — Python, distributed systems"'

    prof = _profile(skills=["Python"])
    t = skills_tuneup(prof, "", {"Python": 1}, llm=_LLM())
    assert t.headline == "Senior Backend Engineer — Python, distributed systems"   # quotes stripped


def test_target_role_defaults_to_first_preference():
    assert skills_tuneup(_profile(skills=["Python"]), "", {}).target_role == "Backend Engineer"
    assert skills_tuneup(_profile(skills=["Python"]), "", {}, target_role="SRE").target_role == "SRE"


def test_to_dict_contract():
    d = skills_tuneup(_profile(skills=["Python"]), "", {"Python": 1}).to_dict()
    assert set(d) == {"target_role", "skills_to_list", "skills_line", "suggested_additions",
                      "lead_with", "gaps_to_develop", "headline", "about", "demand_source"}


# --- endpoint ---------------------------------------------------------------

def _client_and_headers():
    from fastapi.testclient import TestClient
    from jobsearch.api.app import create_app
    from jobsearch.engines.integration import MockTokenExchanger

    c = TestClient(create_app(exchanger=MockTokenExchanger()))
    c.post("/api/v1/auth/register",
           json={"email": "t@demo.com", "password": "supersecret", "full_name": "T"})
    tok = c.post("/api/v1/auth/login",
                 json={"email": "t@demo.com", "password": "supersecret"}).json()
    return c, {"Authorization": f"Bearer {tok['access_token']}"}


def test_skill_demand_counts_concrete_skills_not_titles_or_boilerplate():
    from jobsearch.api.state import AppState
    from jobsearch.api.routers.users import _skill_demand
    from jobsearch.engines.integration import MockTokenExchanger
    from jobsearch.models import JobPosting

    state = AppState(exchanger=MockTokenExchanger())
    state.jobs.add(JobPosting(
        owner_id="u1", title="Senior Director", company="Acme",
        requirements=["IT Director", "software engineer", "Bachelor's degree required",
                      "Kubernetes", "Agile"],
        description="We run on AWS and Docker.",
    ))
    keys = {k.lower() for k in _skill_demand(state, "u1")}
    assert "it director" not in keys and "software engineer" not in keys
    assert "bachelor's degree required" not in keys
    assert {"kubernetes", "agile", "aws", "docker"} <= keys   # concrete skills survive


def test_skills_tuneup_endpoint_returns_paste_ready_material():
    c, h = _client_and_headers()
    c.put("/api/v1/users/me", headers=h, json={"skills": ["Python", "Flask"]})
    out = c.get("/api/v1/users/me/skills-tuneup", headers=h)
    assert out.status_code == 200
    body = out.json()
    assert "Python" in body["skills_to_list"] and body["skills_line"]
    # no matches seeded → demand can't be gauged, said honestly; nothing fabricated
    assert "no matches" in body["demand_source"]
    assert set(body) >= {"skills_line", "gaps_to_develop", "headline", "about"}

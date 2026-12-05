"""A2.2 — auto-populate the Career Evidence Vault from the résumé.

The behaviors that make the vault trustworthy: a first sync populates it (all unverified
but preferences verified); a re-sync is idempotent and preserves verifications; editing a
bullet's number returns just that item to unverified; a removed role is marked stale, not
deleted; and the upload endpoint wires it all together.
"""

from __future__ import annotations

from jobsearch.engines.evidence import EvidenceEngine
from jobsearch.models import EvidenceKind, EvidenceSource, UserProfile
from jobsearch.models.user import JobPreferences, SalaryRange
from jobsearch.models.document import Resume
from jobsearch.store import InMemoryRepository

RESUME_V1 = """**Bayete Williams**
IT Director | bayete@example.com

## Summary
Infrastructure leader.

## Experience
**IT Director at Globex** (2019 - Present)
- Reduced infrastructure costs 27% across the org
- Led a team of 12 engineers and cut incident response time 40%

**Systems Engineer at Initech** (2015 - 2019)
- Migrated 15 services to AWS

## Skills
Python, AWS, Kubernetes, Terraform, Active Directory

## Education
**M.S. Computer Science** — State University (2013 - 2015)

## Certifications
AWS Solutions Architect — Amazon
"""


def _engine():
    return EvidenceEngine(repo=InMemoryRepository())


def _resume(text: str) -> Resume:
    return Resume(id="r1", user_id="u1", rendered_text=text)


def _profile() -> UserProfile:
    return UserProfile(
        user_id="u1",
        preferences=JobPreferences(
            salary_range=SalaryRange(minimum=150000, maximum=200000),
            target_locations=["Remote", "New York, NY"],
            seniority="director",
            target_roles=["IT Director", "Head of Infrastructure"],
        ),
    )


def test_first_sync_populates_vault_unverified_with_verified_preferences():
    eng = _engine()
    res = eng.sync_from_resume("u1", _resume(RESUME_V1), profile=_profile())

    items = eng.evidence.find(user_id="u1")
    kinds = {k: [i for i in items if i.kind == k] for k in EvidenceKind}
    assert len(kinds[EvidenceKind.employment]) == 2            # two roles
    assert any("Globex" == i.company for i in kinds[EvidenceKind.employment])
    assert len(kinds[EvidenceKind.accomplishment]) >= 3        # the bullets
    assert {"Python", "AWS", "Kubernetes"} <= {i.skill_name for i in kinds[EvidenceKind.skill]}
    assert kinds[EvidenceKind.education] and kinds[EvidenceKind.certification]

    # Everything résumé-sourced is unverified; preferences are seeded verified.
    resume_items = [i for i in items if i.source == EvidenceSource.resume]
    assert resume_items and all(i.verified is False for i in resume_items)
    prefs = kinds[EvidenceKind.preference]
    assert prefs and all(i.verified is True for i in prefs)
    assert res.created == len(items) and res.reverified == 0


def test_quantified_accomplishment_gets_figures():
    eng = _engine()
    eng.sync_from_resume("u1", _resume(RESUME_V1))
    acc = [i for i in eng.evidence.find(user_id="u1")
           if i.kind == EvidenceKind.accomplishment and any(f.value == "27%" for f in i.figures)]
    assert acc, "expected an accomplishment carrying the 27% figure"
    fig = next(f for f in acc[0].figures if f.value == "27%")
    assert fig.unit == "percent" and "cost" in fig.label.lower()


def test_resync_same_file_is_idempotent_and_preserves_verification():
    eng = _engine()
    eng.sync_from_resume("u1", _resume(RESUME_V1), profile=_profile())
    before = {i.id for i in eng.evidence.find(user_id="u1")}

    # user verifies a skill
    sk = next(i for i in eng.evidence.find(user_id="u1") if i.kind == EvidenceKind.skill)
    sk.mark_verified()
    eng.evidence.add(sk)

    res2 = eng.sync_from_resume("u1", _resume(RESUME_V1), profile=_profile())
    after = {i.id for i in eng.evidence.find(user_id="u1")}
    assert after == before                      # zero new items
    assert res2.created == 0 and res2.stale == 0
    assert eng.evidence.get(sk.id).verified is True   # verification survived the re-sync


def test_editing_a_bullet_number_reverifies_only_that_item():
    eng = _engine()
    eng.sync_from_resume("u1", _resume(RESUME_V1))
    # verify every accomplishment
    for i in eng.evidence.find(user_id="u1"):
        if i.kind == EvidenceKind.accomplishment:
            i.mark_verified(); eng.evidence.add(i)

    edited = RESUME_V1.replace("costs 27%", "costs 31%")
    res = eng.sync_from_resume("u1", _resume(edited))

    assert res.reverified == 1 and res.created == 0
    changed = [i for i in eng.evidence.find(user_id="u1")
               if i.kind == EvidenceKind.accomplishment and "31%" in i.text]
    assert changed and changed[0].verified is False          # the edited one re-opened
    others = [i for i in eng.evidence.find(user_id="u1")
              if i.kind == EvidenceKind.accomplishment and "31%" not in i.text]
    assert others and all(i.verified for i in others)        # nothing else moved


def test_removed_role_is_marked_stale_not_deleted():
    eng = _engine()
    eng.sync_from_resume("u1", _resume(RESUME_V1))
    initech = next(i for i in eng.evidence.find(user_id="u1")
                   if i.kind == EvidenceKind.employment and i.company == "Initech")

    without_initech = RESUME_V1.split("**Systems Engineer at Initech**")[0] + "\n## Skills\nPython, AWS\n"
    res = eng.sync_from_resume("u1", _resume(without_initech))

    still = eng.evidence.get(initech.id)
    assert still is not None and still.origin_stale is True   # marked, not deleted
    assert res.stale >= 1


def test_empty_resume_is_a_noop():
    eng = _engine()
    res = eng.sync_from_resume("u1", _resume("   "))
    assert res.total == 0 and eng.evidence.find(user_id="u1") == []


# --- end to end through the upload endpoint --------------------------------
def test_upload_endpoint_populates_the_vault(client_factory=None):
    from fastapi.testclient import TestClient
    from jobsearch.api.app import create_app
    from jobsearch.api.state import AppState
    from jobsearch.config import Settings
    from jobsearch.engines.integration import MockTokenExchanger

    state = AppState(settings=Settings(llm_provider="mock", embedding_provider="mock"),
                     exchanger=MockTokenExchanger())
    c = TestClient(create_app(state=state))
    c.post("/api/v1/auth/register",
           json={"email": "e@demo.com", "password": "supersecret", "full_name": "E"})
    tok = c.post("/api/v1/auth/login",
                 json={"email": "e@demo.com", "password": "supersecret"}).json()
    h = {"Authorization": f"Bearer {tok['access_token']}"}

    up = c.post("/api/v1/resumes/upload", headers=h,
                files={"file": ("resume.md", RESUME_V1.encode(), "text/markdown")})
    assert up.status_code == 201
    me = c.get("/api/v1/users/me", headers=h).json()
    items = state.evidence.find(user_id=me["id"])
    assert any(i.kind == EvidenceKind.skill for i in items)
    assert any(i.kind == EvidenceKind.employment for i in items)

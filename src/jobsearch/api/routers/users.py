"""§5.1 Users & preferences."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    PreferencesUpdate,
    ProfileUpdate,
    SkillAttestRequest,
    SkillPrepRequest,
    UserOut,
)
from jobsearch.models import UserProfile
from jobsearch.models.common import utcnow
from jobsearch.models.user import JobPreferences

router = APIRouter(prefix="/api/v1/users", tags=["users"])


def _profile(state: StateDep, user_id: str) -> UserProfile:
    prof = state.profiles.get(user_id)
    if prof is None:
        prof = state.profiles.add(UserProfile(user_id=user_id))
    return prof


def _user_out(user) -> UserOut:
    return UserOut(
        id=user.id, email=user.email, full_name=user.full_name, location=user.location,
        notify_status_email=getattr(user, "notify_status_email", False),
    )


@router.get("/me", response_model=UserOut)
def get_me(user: CurrentUser) -> UserOut:
    return _user_out(user)


@router.put("/me", response_model=UserOut)
def update_me(body: ProfileUpdate, user: CurrentUser, state: StateDep) -> UserOut:
    prof = _profile(state, user.id)
    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(prof, field, value)
    state.profiles.add(prof)  # persist the mutation
    user.updated_at = utcnow()
    state.users.add(user)
    return _user_out(user)


@router.put("/me/email-notifications", response_model=UserOut)
def set_email_notifications(user: CurrentUser, state: StateDep, enabled: bool) -> UserOut:
    """Opt in/out of emailed application-status updates (consent, off by default)."""
    user.notify_status_email = bool(enabled)
    user.updated_at = utcnow()
    state.users.add(user)
    return _user_out(user)


@router.get("/me/profile", response_model=UserProfile)
def get_profile(user: CurrentUser, state: StateDep) -> UserProfile:
    return _profile(state, user.id)


@router.get("/me/preferences", response_model=JobPreferences)
def get_preferences(user: CurrentUser, state: StateDep) -> JobPreferences:
    return _profile(state, user.id).preferences


@router.put("/me/preferences", response_model=JobPreferences)
def update_preferences(
    body: PreferencesUpdate, user: CurrentUser, state: StateDep
) -> JobPreferences:
    prof = _profile(state, user.id)
    prefs = prof.preferences
    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(prefs, field, value)
    prof.preferences = prefs
    state.profiles.add(prof)  # persist the mutation
    return prof.preferences


@router.get("/me/preferences/suggested")
def suggested_preferences(user: CurrentUser, state: StateDep) -> dict:
    """Preferences inferred from the jobs the user actually reaped (email alerts + direct
    sources) — the most common categories, titles, and keywords. The UI can offer these
    as a one-tap starting point; the user confirms/edits (preferences stay user-owned).
    Also reports whether preferences are currently set."""
    from jobsearch.engines.sourcing.relevance import infer_preferences, preference_terms

    prof = _profile(state, user.id)
    mine = [j for j in state.jobs.all()
            if getattr(j, "owner_id", "") == user.id and not getattr(j, "is_sample", False)]
    return {
        "suggested": infer_preferences(mine),
        "has_preferences": bool(preference_terms(prof.preferences)),
        "sampled_jobs": len(mine),
    }


def _skill_demand(state: StateDep, user_id: str) -> dict[str, int]:
    """How many of the user's own target postings ask for each skill — a demand signal built from
    their matches, no external data. Counts each skill once per posting (display casing kept).

    Uses concrete lexicon skills only (``extract_skills``), not verbatim requirement phrases, so the
    signal — and especially the gaps presented as "skills worth building" — never includes job
    titles or requirement boilerplate ("IT Director", "Bachelor's degree required")."""
    from jobsearch.engines.sourcing.skills import extract_skills

    counts: dict[str, int] = {}
    display: dict[str, str] = {}
    for j in state.jobs.all():
        if getattr(j, "owner_id", "") != user_id or getattr(j, "is_sample", False):
            continue
        reqs_text = " . ".join(getattr(j, "requirements", []) or [])
        skills = extract_skills(reqs_text, limit=20)
        skills += extract_skills(getattr(j, "description", "") or "", limit=12)
        for s in {x for x in skills if x.strip()}:   # once per posting
            key = s.lower()
            counts[key] = counts.get(key, 0) + 1
            display.setdefault(key, s)
    return {display[k]: v for k, v in counts.items()}


def _resume_text(state: StateDep, user_id: str, resume_id: str) -> str:
    if resume_id:
        r = state.resumes.get(resume_id)
        if r is None or getattr(r, "user_id", "") != user_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")
        return r.rendered_text or ""
    mine = [r for r in state.resumes.all()
            if getattr(r, "user_id", "") == user_id and (r.rendered_text or "").strip()]
    mine.sort(key=lambda r: str(getattr(r, "updated_at", "") or getattr(r, "created_at", "") or ""),
              reverse=True)
    return (mine[0].rendered_text if mine else "") or ""


@router.get("/me/skills-tuneup")
def skills_tuneup_endpoint(
    user: CurrentUser, state: StateDep,
    resume_id: str = Query("", description="use this résumé's text (default: your most recent)"),
    target_role: str = Query("", description="override the target role (default: your first preference)"),
) -> dict:
    """Copy/paste-ready **Profile skills tune-up** for LinkedIn or any other profile.

    We don't (and can't) write to LinkedIn — this hands back ready-to-paste material: a skills list
    ordered to lead with what's in demand across YOUR matches, plus a headline and About. It only
    ever lists skills you genuinely have (from your profile or résumé); in-demand skills you *don't*
    have are returned separately as `gaps_to_develop` to consider — never mixed into the paste line,
    so you never list a skill you can't back up."""
    from jobsearch.engines.profile_tuneup import skills_tuneup

    profile = _profile(state, user.id)
    tune = skills_tuneup(
        profile,
        _resume_text(state, user.id, resume_id),
        _skill_demand(state, user.id),
        target_role=target_role,
        llm=getattr(state.resume_assistant, "premium", None),
    )
    return tune.to_dict()


def _evidenced_skills(state: StateDep, user_id: str, resume_id: str = "") -> list[str]:
    """Skills the user demonstrably has: stored profile skills + skills mined from their résumé."""
    from jobsearch.engines.sourcing.skills import extract_skills

    prof = _profile(state, user_id)
    return list(prof.skills or []) + extract_skills(_resume_text(state, user_id, resume_id), limit=40)


@router.get("/me/claimable-skills")
def claimable_skills_endpoint(
    user: CurrentUser,
    state: StateDep,
    job_id: str = Query(..., description="the target job posting"),
    resume_id: str = Query("", description="résumé to count as evidence (default: your most recent)"),
) -> dict:
    """Skills a job asks for that you haven't claimed yet — candidates to **attest**.

    Postings over-list technologies and expect varying depth; you may genuinely hold a required
    skill your résumé doesn't spell out. This surfaces those so you can confirm the ones you have
    (POST them to `/me/skills/attest`) — then tailoring can surface them and ATS will count them.
    Nothing is claimed on your behalf; you decide what's true."""
    job = state.jobs.get(job_id)
    if job is None or (getattr(job, "owner_id", "") not in ("", user.id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    from jobsearch.engines.skill_claim import claimable_skills

    evidenced = _evidenced_skills(state, user.id, resume_id)
    claimable = claimable_skills(
        getattr(job, "requirements", []) or [], getattr(job, "description", "") or "",
        evidenced=evidenced,
    )
    return {
        "job_posting_id": job.id,
        "job_title": getattr(job, "title", ""),
        "already_have": sorted({s for s in evidenced if s.strip()}, key=str.lower),
        "claimable": claimable,
    }


@router.post("/me/skills/attest", response_model=UserProfile)
def attest_skills(body: SkillAttestRequest, user: CurrentUser, state: StateDep) -> UserProfile:
    """Confirm skills you genuinely hold — merged into your profile (de-duplicated), so every
    engine can surface them honestly. Your attestation is the evidence; nothing is auto-added."""
    prof = _profile(state, user.id)
    have = {(s or "").strip().lower() for s in (prof.skills or [])}
    added = []
    for s in body.skills or []:
        s = (s or "").strip()
        if s and s.lower() not in have:
            have.add(s.lower())
            added.append(s)
    if added:
        prof.skills = list(prof.skills or []) + added
        state.profiles.add(prof)
    return prof


@router.post("/me/skill-prep")
def skill_prep_endpoint(body: SkillPrepRequest, user: CurrentUser, state: StateDep) -> dict:
    """Foundational talking points so you can speak to a skill credibly in an interview — what it
    is, the core concepts to be ready on, and how to frame your own experience. Honest prep: it
    teaches foundations and never invents experience for you."""
    skill = (body.skill or "").strip()
    if not skill:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "a skill is required")
    role = ""
    if body.job_posting_id:
        job = state.jobs.get(body.job_posting_id)
        if job is not None:
            role = getattr(job, "title", "") or ""
    if not role:
        prof = _profile(state, user.id)
        prefs = getattr(prof, "preferences", None)
        role = (prefs.target_roles[0] if prefs and prefs.target_roles else "")
    from jobsearch.engines.skill_claim import skill_talking_points

    dbg: list = [] if getattr(body, "debug", False) else None
    prep = skill_talking_points(
        skill, role=role, llm=getattr(state.resume_assistant, "premium", None), debug=dbg
    )
    out = prep.to_dict()
    if dbg is not None:
        out["_debug"] = dbg
    return out

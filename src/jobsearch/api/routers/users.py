"""§5.1 Users & preferences."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import PreferencesUpdate, ProfileUpdate, UserOut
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

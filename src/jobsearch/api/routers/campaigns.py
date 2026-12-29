"""Campaigns — a curated, goal-oriented application push.

A campaign suggests which in-scope jobs to apply to, announces freshly-reaped matches and asks
to add them, and — with the user's standing permission — auto-applies the accepted worklist.
Automation runs ONLY through the auto-apply grant path, which never submits autonomously: a run
queues each worklist job for the user's per-application approval (or an assisted Apply click).
Every endpoint is owner-scoped.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.models import CampaignScope
from jobsearch.models.campaign import CAMPAIGN_ACTIVE, CAMPAIGN_ARCHIVED, CAMPAIGN_PAUSED

router = APIRouter(prefix="/api/v1/campaigns", tags=["campaigns"])


# ---- schemas -------------------------------------------------------------
class ScopeIn(BaseModel):
    min_fit: float = 70.0
    title_keywords: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    remote: Optional[bool] = None
    categories: list[str] = Field(default_factory=list)


class CreateCampaignRequest(BaseModel):
    name: str = ""
    goal: str = ""
    scope: Optional[ScopeIn] = None
    auto_apply: bool = False
    mode: str = "auto"  # auto | assisted
    max_submits: int = 10
    daily_cap: int = 5
    require_verified: bool = True


class SetStatusRequest(BaseModel):
    status: str  # active | paused | archived


class JobIdsRequest(BaseModel):
    job_ids: list[str] = Field(default_factory=list)


class AutoApplyRequest(BaseModel):
    on: bool
    mode: str = "auto"
    max_submits: int = 10
    daily_cap: int = 5
    require_verified: bool = True
    interval_minutes: int = 0


class CampaignOut(BaseModel):
    id: str
    name: str
    goal: str
    status: str
    scope: ScopeIn
    job_ids: list[str]
    suggested_job_ids: list[str]
    declined_job_ids: list[str]
    auto_apply: bool
    grant_id: str
    created_at: str
    updated_at: str
    last_swept_at: Optional[str] = None
    # live counts
    worklist: int = 0
    suggested: int = 0
    applied: int = 0
    pending_approval: int = 0
    tailor_recommended: int = 0


class SuggestionOut(BaseModel):
    job_id: str
    title: str
    company: str
    score: int
    verdict: str
    reason: str
    tailor: bool
    tailor_reason: str
    announced: bool


class JobVersionPlanOut(BaseModel):
    job_id: str
    title: str
    company: str
    fit: int
    action: str  # applied | reuse | tailor | as_is
    recommendation: str
    best_version: Optional[int] = None
    best_label: str = ""
    covered: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    applied_version: Optional[int] = None


class CampaignVersionPlanOut(BaseModel):
    """Per-job résumé-version strategy for a campaign + a rollup of where each version was applied."""
    campaign_id: str
    resume_id: str = ""         # the résumé the plan is for ("" when the user has no résumé yet)
    items: list[JobVersionPlanOut] = Field(default_factory=list)
    #: version -> job_ids it was applied to within the campaign (0 = applied before version history)
    applied_by_version: dict[int, list[str]] = Field(default_factory=dict)


# ---- helpers -------------------------------------------------------------
def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _out(state, camp) -> CampaignOut:
    v = state.campaigns.view(camp)
    return CampaignOut(
        id=camp.id, name=camp.name, goal=camp.goal, status=camp.status,
        scope=ScopeIn(**camp.scope.model_dump()),
        job_ids=camp.job_ids, suggested_job_ids=camp.suggested_job_ids,
        declined_job_ids=camp.declined_job_ids, auto_apply=camp.auto_apply,
        grant_id=camp.grant_id, created_at=camp.created_at.isoformat(),
        updated_at=camp.updated_at.isoformat(), last_swept_at=_iso(camp.last_swept_at),
        worklist=v.worklist, suggested=v.suggested, applied=v.applied,
        pending_approval=v.pending_approval, tailor_recommended=v.tailor_recommended,
    )


def _require(state, campaign_id: str, user) :
    camp = state.campaigns.get(campaign_id, user.id)
    if camp is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "campaign not found")
    return camp


# ---- CRUD ----------------------------------------------------------------
@router.get("")
def list_campaigns(user: CurrentUser, state: StateDep) -> list[CampaignOut]:
    return [_out(state, c) for c in state.campaigns.list(user.id)]


def _scope_options_payload(user, state) -> dict:
    """Dropdown options + suggested defaults for the campaign scope, grounded in the user's own
    matches + saved preferences. Shared by `/scope-options` and the wizard."""
    from jobsearch.models.common import utcnow

    profile = state.profiles.get(user.id)
    prefs = profile.preferences if profile else None
    jobs = state.jobs.all()

    loc_freq: dict[str, int] = {}
    cat_freq: dict[str, int] = {}
    role_freq: dict[str, int] = {}
    for j in jobs:
        if j.location:
            loc_freq[j.location] = loc_freq.get(j.location, 0) + 1
        if j.category:
            cat_freq[j.category] = cat_freq.get(j.category, 0) + 1
        t = (j.title or "").strip()
        if t:
            role_freq[t] = role_freq.get(t, 0) + 1

    def _opts(freq: dict, extra: list, cap: int = 60) -> list[dict]:
        merged = dict(freq)
        for v in extra or []:                      # a saved preference always appears as an option
            v = (v or "").strip()
            if v:
                merged.setdefault(v, 0)
        ordered = sorted(merged.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:cap]
        return [{"value": k, "count": c} for k, c in ordered]

    top = lambda d, n: [k for k, _ in sorted(d.items(), key=lambda kv: -kv[1])[:n]]  # noqa: E731
    pref_roles = list(prefs.target_roles) if prefs else []
    pref_locs = list(prefs.target_locations) if prefs else []
    pref_cats = list(prefs.job_categories) if prefs else []

    options = {
        "locations": _opts(loc_freq, pref_locs),
        "categories": _opts(cat_freq, pref_cats),
        "roles": _opts(role_freq, pref_roles),
        "remote": [
            {"value": None, "label": "Any"},
            {"value": True, "label": "Remote only"},
            {"value": False, "label": "On-site or hybrid"},
        ],
    }

    # Suggested selections — their most recent campaign scope (their own prior choices) wins.
    prior = None
    camps = state.campaigns.list(user.id)
    if camps:
        prior = max(camps, key=lambda c: (c.updated_at or c.created_at)).scope
    prior_set = bool(prior and (prior.title_keywords or prior.locations or prior.categories))
    if prior_set:
        sug_roles, sug_locs, sug_cats = (list(prior.title_keywords), list(prior.locations),
                                         list(prior.categories))
        sug_remote, sug_min_fit, source = prior.remote, (prior.min_fit or 70.0), "previous campaign"
    else:
        sug_roles = pref_roles or top(cat_freq, 2) or top(role_freq, 2)
        sug_locs = pref_locs or top(loc_freq, 2)
        sug_cats = pref_cats or top(cat_freq, 3)
        sug_remote = prefs.remote_ok if prefs else None
        sug_min_fit = 70.0
        source = "preferences" if (pref_roles or pref_locs or pref_cats) else "your matches"

    # Suggested name + goal text, composed only from the picks above.
    role_label = sug_roles[0] if sug_roles else (sug_cats[0] if sug_cats else "Job")
    if sug_remote is True:
        loc_phrase = " (remote)"
    elif sug_locs:
        loc_phrase = f" in {', '.join(sug_locs[:2])}"
    else:
        loc_phrase = ""
    goal_roles = ", ".join(sug_roles[:2]) if sug_roles else "strong-fit"

    return {
        "options": options,
        "suggested": {
            "name": f"{role_label} applications · {utcnow().strftime('%b %Y')}",
            "goal": f"Apply to strong-fit {goal_roles} roles{loc_phrase}.",
            "scope": {
                "title_keywords": sug_roles, "locations": sug_locs, "categories": sug_cats,
                "remote": sug_remote, "min_fit": sug_min_fit,
            },
            "auto_apply": False, "mode": "assisted",
            "max_submits": 25, "daily_cap": 10, "require_verified": True,
        },
        "basis": {"source": source, "matches": len(jobs),
                  "from_preferences": bool(pref_roles or pref_locs or pref_cats),
                  "from_previous_campaign": prior_set},
    }


@router.get("/scope-options")
def scope_options(user: CurrentUser, state: StateDep) -> dict:
    """Dropdown options AND suggested defaults for the campaign-scope form.

    Every targeting field (role, location, category, remote, min-fit) should be a pre-populated
    dropdown, not free text — the options here are grounded in the user's own matches + saved
    preferences. The form also arrives **pre-filled**: `suggested` carries sensible selections
    drawn from what we know about them and their past choices. The user edits everything."""
    return _scope_options_payload(user, state)


@router.get("/wizard")
def campaign_wizard(user: CurrentUser, state: StateDep) -> dict:
    """A guided, pre-filled **new-campaign wizard** — the easy-mode way to create a campaign.

    Returns an ordered step plan (name → targets → how-it-runs → review) plus the grounded
    dropdown `options` and the `prefill` values (name, goal, scope, automation), so every field
    arrives filled from what we know about the user and their past choices. The frontend renders
    this as a stepper; the user confirms/edits and launches, and `submit` says how to create it.
    Each step has a plain `prompt` the assistant can speak."""
    payload = _scope_options_payload(user, state)
    opts, sug, basis = payload["options"], payload["suggested"], payload["basis"]
    source_phrase = {"previous campaign": "your last campaign",
                     "preferences": "your saved preferences",
                     "your matches": "your matches"}.get(basis["source"], "your data")

    steps = [
        {
            "number": 1, "key": "name",
            "title": "Name your campaign",
            "prompt": "Let's name it. I've suggested one — change it if you like.",
            "fields": [
                {"name": "name", "label": "Campaign name", "type": "text",
                 "value": sug["name"], "required": True},
                {"name": "goal", "label": "Goal (optional)", "type": "textarea",
                 "value": sug["goal"], "placeholder": "What are you going for?"},
            ],
        },
        {
            "number": 2, "key": "targets",
            "title": "What it looks for",
            "prompt": "Which roles and where? Pick from your matches — I've pre-selected the likely ones.",
            "fields": [
                {"name": "title_keywords", "label": "Roles / keywords", "type": "multiselect",
                 "options_key": "roles", "value": sug["scope"]["title_keywords"], "allow_custom": True},
                {"name": "locations", "label": "Locations", "type": "multiselect",
                 "options_key": "locations", "value": sug["scope"]["locations"], "allow_custom": True},
                {"name": "categories", "label": "Categories", "type": "multiselect",
                 "options_key": "categories", "value": sug["scope"]["categories"], "allow_custom": True},
                {"name": "remote", "label": "Remote", "type": "select",
                 "options_key": "remote", "value": sug["scope"]["remote"]},
                {"name": "min_fit", "label": "Minimum fit", "type": "slider",
                 "min": 50, "max": 95, "step": 5, "value": sug["scope"]["min_fit"],
                 "help": "Only surface matches at least this strong."},
            ],
        },
        {
            "number": 3, "key": "automation",
            "title": "How it runs",
            "prompt": "Apply yourself, or have me queue each match for your one-tap approval?",
            "note": "Nothing is ever submitted without you — auto-apply only queues jobs for your approval.",
            "fields": [
                {"name": "auto_apply", "label": "Let the campaign queue applications for me",
                 "type": "toggle", "value": sug["auto_apply"]},
                {"name": "mode", "label": "When queuing", "type": "select", "depends_on": "auto_apply",
                 "options": [{"value": "assisted", "label": "I approve each one (recommended)"},
                             {"value": "auto", "label": "Queue automatically for my approval"}],
                 "value": sug["mode"]},
                {"name": "daily_cap", "label": "Max per day", "type": "number",
                 "depends_on": "auto_apply", "value": sug["daily_cap"]},
                {"name": "max_submits", "label": "Max in total", "type": "number",
                 "depends_on": "auto_apply", "value": sug["max_submits"]},
                {"name": "require_verified", "label": "Verified postings only", "type": "toggle",
                 "value": sug["require_verified"]},
            ],
        },
        {
            "number": 4, "key": "review",
            "title": "Review & launch",
            "prompt": "Here's your campaign — launch it and I'll walk you through what's next.",
            "summary_of": ["name", "targets", "automation"],
            "primary": {"label": "Launch campaign", "action": "create"},
        },
    ]

    return {
        "title": "Set up your campaign",
        "intro": (f"Answer a few quick questions and I'll build it. Everything's pre-filled from "
                  f"{source_phrase} — just confirm or tweak."),
        "count": len(steps),
        "steps": steps,
        "options": opts,
        "prefill": sug,
        "basis": basis,
        # How to create it once the user confirms: POST the assembled body, then open the
        # post-create walkthrough (GET /campaigns/{id}/walkthrough) to narrate what's next.
        "submit": {
            "method": "POST", "path": "/api/v1/campaigns",
            "then_walkthrough": True,
            "body_shape": {
                "name": "<name>", "goal": "<goal>",
                "scope": {"title_keywords": [], "locations": [], "categories": [],
                          "remote": None, "min_fit": 70},
                "auto_apply": False, "mode": "assisted",
                "max_submits": 25, "daily_cap": 10, "require_verified": True,
            },
        },
    }


@router.post("", status_code=status.HTTP_201_CREATED)
def create_campaign(body: CreateCampaignRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    scope = CampaignScope(**body.scope.model_dump()) if body.scope else CampaignScope()
    camp = state.campaigns.create(
        user.id, name=body.name, goal=body.goal, scope=scope, auto_apply=body.auto_apply,
        mode=body.mode, max_submits=body.max_submits, daily_cap=body.daily_cap,
        require_verified=body.require_verified,
    )
    return _out(state, camp)


@router.get("/{campaign_id}")
def get_campaign(campaign_id: str, user: CurrentUser, state: StateDep) -> CampaignOut:
    return _out(state, _require(state, campaign_id, user))


@router.get("/{campaign_id}/walkthrough")
def campaign_walkthrough(campaign_id: str, user: CurrentUser, state: StateDep) -> dict:
    """A plain-language, step-by-step walk of THIS campaign, for the assistant to narrate when a
    campaign is started (or any time it's confusing). Each step speaks one sentence tied to the
    campaign's real numbers, names what the part is, and offers the single next move; ``current``
    points at the first step that still needs the user. The campaign screen is dense — this makes
    quick sense of it and shows how to begin."""
    from jobsearch.engines.assistant.campaign_walk import CampaignWalkState, walk_campaign

    camp = _require(state, campaign_id, user)
    v = state.campaigns.view(camp)
    # v.suggested counts only matches already announced by a sweep; a freshly-started campaign has
    # 0 there even when in-scope matches exist. Scan live (like the next-step nudge) so the walk
    # reflects what's actually waiting, not a stale announced count.
    suggested = v.suggested or len(state.campaigns.suggest(camp, limit=25))
    st = CampaignWalkState(
        name=camp.name, status=camp.status,
        roles=list(camp.scope.title_keywords), locations=list(camp.scope.locations),
        remote=camp.scope.remote, min_fit=camp.scope.min_fit,
        categories=list(camp.scope.categories),
        suggested=suggested, worklist=v.worklist, applied=v.applied,
        pending_approval=v.pending_approval, tailor_recommended=v.tailor_recommended,
        auto_apply=camp.auto_apply,
    )
    out = walk_campaign(st)
    out["campaign_id"] = camp.id
    return out


@router.post("/{campaign_id}/status")
def set_status(campaign_id: str, body: SetStatusRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    if body.status not in (CAMPAIGN_ACTIVE, CAMPAIGN_PAUSED, CAMPAIGN_ARCHIVED):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "invalid status")
    _require(state, campaign_id, user)
    camp = state.campaigns.set_status(campaign_id, user.id, body.status)
    return _out(state, camp)


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_campaign(campaign_id: str, user: CurrentUser, state: StateDep) -> None:
    _require(state, campaign_id, user)
    state.campaigns.delete(campaign_id, user.id)


# ---- suggestions + curation ---------------------------------------------
@router.get("/{campaign_id}/suggestions")
def suggestions(
    campaign_id: str, user: CurrentUser, state: StateDep,
    limit: int = Query(5, ge=1, le=25),
) -> list[SuggestionOut]:
    camp = _require(state, campaign_id, user)
    return [SuggestionOut(**s.__dict__) for s in state.campaigns.suggest(camp, limit=limit)]


@router.post("/{campaign_id}/accept")
def accept(campaign_id: str, body: JobIdsRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    camp = _require(state, campaign_id, user)
    return _out(state, state.campaigns.accept(camp, body.job_ids))


@router.post("/{campaign_id}/decline")
def decline(campaign_id: str, body: JobIdsRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    camp = _require(state, campaign_id, user)
    return _out(state, state.campaigns.decline(camp, body.job_ids))


@router.post("/{campaign_id}/remove")
def remove(campaign_id: str, body: JobIdsRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    camp = _require(state, campaign_id, user)
    return _out(state, state.campaigns.remove_jobs(camp, body.job_ids))


@router.get("/{campaign_id}/tailoring")
def tailoring(campaign_id: str, user: CurrentUser, state: StateDep) -> list[dict]:
    camp = _require(state, campaign_id, user)
    return state.campaigns.tailoring_advice(camp)


@router.get("/{campaign_id}/version-plan", response_model=CampaignVersionPlanOut)
def version_plan(
    campaign_id: str, user: CurrentUser, state: StateDep,
    resume_id: str = Query("", description="which résumé to plan with; defaults to your primary"),
) -> CampaignVersionPlanOut:
    """For each worklist job: which saved résumé version to use (reuse / tailor / as-is), and which
    version was already applied — so the assistant suggests the right version where it counts and
    can show where each version went. Defaults to your primary résumé."""
    camp = _require(state, campaign_id, user)
    resume = None
    if resume_id:
        resume = state.resumes.get(resume_id)
        if resume is None or resume.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")
    plan = state.campaigns.version_plan(camp, resume=resume)
    used = resume if resume is not None else state.campaigns._primary_resume(user.id)
    return CampaignVersionPlanOut(
        campaign_id=camp.id,
        resume_id=getattr(used, "id", "") if used is not None else "",
        items=[JobVersionPlanOut(**vars(p)) for p in plan],
        applied_by_version=state.campaigns.applied_versions(camp, resume=used),
    )


# ---- automation ----------------------------------------------------------
@router.post("/{campaign_id}/auto-apply")
def set_auto_apply(campaign_id: str, body: AutoApplyRequest, user: CurrentUser, state: StateDep) -> CampaignOut:
    camp = _require(state, campaign_id, user)
    camp = state.campaigns.set_auto_apply(
        camp, body.on, mode=body.mode, max_submits=body.max_submits,
        daily_cap=body.daily_cap, require_verified=body.require_verified,
        interval_minutes=body.interval_minutes,
    )
    return _out(state, camp)


@router.post("/{campaign_id}/run")
def run(
    campaign_id: str, user: CurrentUser, state: StateDep,
    dry_run: bool = Query(True, description="preview without queuing; false queues for approval"),
    limit: Optional[int] = Query(None, ge=1),
) -> dict:
    """Run the campaign's automation. A dry run previews which worklist jobs would be queued; a
    real run queues them for your per-application approval (nothing is submitted until you
    approve each one). 404/409 when the campaign has no active automation."""
    camp = _require(state, campaign_id, user)
    res = state.campaigns.run(camp, dry_run=dry_run, limit=limit)
    if res is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "campaign has no active automation")
    return {
        "grant_id": res.grant_id, "dry_run": res.dry_run, "eligible": res.eligible,
        "attempted": res.attempted, "submitted": res.submitted,
        "simulated": res.simulated, "detail": res.detail,
        "outcomes": [{"job_id": o.job_id, "title": o.title, "company": o.company,
                      "status": o.status, "detail": o.detail} for o in res.outcomes],
    }

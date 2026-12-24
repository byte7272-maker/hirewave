"""Recruiter contacts — a per-user CRM for the recruiters, referrers, and hiring
contacts helping a seeker land a role.

Add a contact, keep their details and the opportunities they've shared, move them
through a relationship pipeline (new → contacted → active → interviewing → placed →
archived), log each touchpoint, and set a follow-up reminder. Everything is scoped to
the requesting user; a user can only read or change their own contacts.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.models import (
    INTERACTION_KINDS,
    RECRUITER_STAGES,
    RecruiterContact,
    RecruiterInteraction,
    normalize_kind,
    normalize_stage,
)
from jobsearch.models.common import utcnow

router = APIRouter(prefix="/api/v1/recruiters", tags=["recruiters"])


class RecruiterContactIn(BaseModel):
    name: str
    agency: str = ""
    title: str = ""
    email: str = ""
    phone: str = ""
    linkedin_url: str = ""
    specialties: list[str] = Field(default_factory=list)
    source: str = ""
    stage: str = ""              # normalized; blank → default "new"
    notes: str = ""
    job_ids: list[str] = Field(default_factory=list)
    follow_up_at: Optional[datetime] = None
    follow_up_note: str = ""


class RecruiterContactPatch(BaseModel):
    """Partial update — only the fields present are applied (``exclude_unset``)."""

    name: Optional[str] = None
    agency: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin_url: Optional[str] = None
    specialties: Optional[list[str]] = None
    source: Optional[str] = None
    stage: Optional[str] = None
    notes: Optional[str] = None
    job_ids: Optional[list[str]] = None
    follow_up_at: Optional[datetime] = None
    follow_up_note: Optional[str] = None


class InteractionIn(BaseModel):
    kind: str = "note"           # a value in INTERACTION_KINDS; normalized
    note: str = ""
    at: Optional[datetime] = None
    #: Optionally advance the relationship stage in the same call (e.g. logging an
    #: "intro" that moves them to "interviewing"). Blank → stage unchanged.
    stage: str = ""


def _owned(state: StateDep, user: CurrentUser, contact_id: str) -> RecruiterContact:
    c = state.recruiter_contacts.get(contact_id)
    if c is None or c.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recruiter contact not found")
    return c


@router.get("/stages")
def vocab(_user: CurrentUser) -> dict:
    """The fixed relationship stages and touchpoint kinds, so the UI's dropdowns and
    board columns come from the backend (one source of truth)."""
    return {"stages": list(RECRUITER_STAGES), "interaction_kinds": list(INTERACTION_KINDS)}


@router.get("/summary")
def summary(user: CurrentUser, state: StateDep) -> dict:
    """A board header: how many contacts per stage, the total, and how many have an
    overdue follow-up — so the UI can badge "3 to follow up" without walking the list."""
    mine = state.recruiter_contacts.find(user_id=user.id)
    by_stage = {s: 0 for s in RECRUITER_STAGES}
    overdue = 0
    now = utcnow()
    for c in mine:
        by_stage[normalize_stage(c.stage)] = by_stage.get(normalize_stage(c.stage), 0) + 1
        if c.follow_up_overdue(now=now):
            overdue += 1
    return {"total": len(mine), "by_stage": by_stage, "follow_ups_due": overdue}


@router.get("", response_model=list[RecruiterContact])
def list_contacts(
    user: CurrentUser, state: StateDep,
    stage: Optional[str] = Query(None, description="filter to one relationship stage"),
    q: str = Query("", description="case-insensitive search over name/agency/specialties"),
    sort: str = Query("recent", description="recent (last touched) | name | created"),
) -> list[RecruiterContact]:
    """The user's recruiter contacts, filtered and sorted for the list/board view."""
    mine = state.recruiter_contacts.find(user_id=user.id)
    if stage:
        want = normalize_stage(stage)
        mine = [c for c in mine if normalize_stage(c.stage) == want]
    ql = q.strip().lower()
    if ql:
        def _hit(c: RecruiterContact) -> bool:
            hay = " ".join([c.name, c.agency, c.title, c.source, " ".join(c.specialties)]).lower()
            return ql in hay
        mine = [c for c in mine if _hit(c)]
    if sort == "name":
        mine.sort(key=lambda c: c.name.lower())
    elif sort == "created":
        mine.sort(key=lambda c: c.created_at, reverse=True)
    else:  # "recent" — most-recently-touched first, falling back to when added
        mine.sort(key=lambda c: (c.last_contacted_at or c.created_at), reverse=True)
    return mine


@router.post("", response_model=RecruiterContact, status_code=status.HTTP_201_CREATED)
def create_contact(body: RecruiterContactIn, user: CurrentUser, state: StateDep) -> RecruiterContact:
    """Add a recruiter contact. ``name`` is required; ``stage`` defaults to 'new'."""
    if not body.name.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "a name is required")
    contact = RecruiterContact(
        user_id=user.id,
        name=body.name.strip(), agency=body.agency.strip(), title=body.title.strip(),
        email=body.email.strip(), phone=body.phone.strip(),
        linkedin_url=body.linkedin_url.strip(),
        specialties=[s.strip() for s in body.specialties if s.strip()],
        source=body.source.strip(), stage=normalize_stage(body.stage),
        notes=body.notes, job_ids=list(dict.fromkeys(body.job_ids)),
        follow_up_at=body.follow_up_at, follow_up_note=body.follow_up_note.strip(),
    )
    return state.recruiter_contacts.add(contact)


@router.get("/{contact_id}", response_model=RecruiterContact)
def get_contact(contact_id: str, user: CurrentUser, state: StateDep) -> RecruiterContact:
    return _owned(state, user, contact_id)


@router.patch("/{contact_id}", response_model=RecruiterContact)
def update_contact(
    contact_id: str, body: RecruiterContactPatch, user: CurrentUser, state: StateDep
) -> RecruiterContact:
    """Update a contact. Only the fields you send change; ``stage`` is normalized."""
    contact = _owned(state, user, contact_id)
    data = body.model_dump(exclude_unset=True)
    if "name" in data and not str(data["name"]).strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "name cannot be blank")
    if "stage" in data:
        data["stage"] = normalize_stage(data["stage"])
    if "specialties" in data and data["specialties"] is not None:
        data["specialties"] = [s.strip() for s in data["specialties"] if s.strip()]
    if "job_ids" in data and data["job_ids"] is not None:
        data["job_ids"] = list(dict.fromkeys(data["job_ids"]))
    for key, value in data.items():
        setattr(contact, key, value)
    contact.updated_at = utcnow()
    return state.recruiter_contacts.add(contact)


@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_contact(contact_id: str, user: CurrentUser, state: StateDep) -> None:
    _owned(state, user, contact_id)
    state.recruiter_contacts.delete(contact_id)


@router.post("/{contact_id}/interactions", response_model=RecruiterContact)
def log_interaction(
    contact_id: str, body: InteractionIn, user: CurrentUser, state: StateDep
) -> RecruiterContact:
    """Log a touchpoint (call/email/meeting/…) against a contact — appends it to the
    history, advances ``last_contacted_at``, and optionally moves the stage. Returns the
    updated contact so the UI re-renders the whole card."""
    contact = _owned(state, user, contact_id)
    contact.log_interaction(RecruiterInteraction(
        kind=normalize_kind(body.kind), note=body.note.strip(),
        at=body.at or utcnow(),
    ))
    if body.stage.strip():
        contact.stage = normalize_stage(body.stage)
    return state.recruiter_contacts.add(contact)

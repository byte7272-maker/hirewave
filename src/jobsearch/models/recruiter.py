"""Recruiter contacts — a lightweight CRM for the people helping a seeker land a role.

Job seekers work with recruiters (agency and in-house), referrers, and hiring-manager
contacts, and lose track of who said what. This model is the "add and track your
recruiter contacts" record: who they are and how to reach them, the relationship stage,
the opportunities they've shared, a running log of touchpoints, and an optional
follow-up reminder — so the next conversation starts from what already happened.

It's a plain per-user :class:`DomainModel` (stored like every other resource, indexed by
``user_id``); interactions are embedded, not a separate table, so a contact is one row
you read and write whole. Keep domain rules here (valid stage/kind, how a logged
touchpoint updates ``last_contacted_at``) so the router and the assistant agree.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow

#: The relationship pipeline, ordered from first-added to closed-out. Free-text is
#: rejected so a board/filter can rely on these buckets.
RECRUITER_STAGES: tuple[str, ...] = (
    "new",           # added, not yet contacted
    "contacted",     # you've reached out, no reply yet
    "active",        # a live conversation
    "interviewing",  # they've put you in front of an employer
    "placed",        # resulted in an offer / role
    "archived",      # inactive — kept for history
)
DEFAULT_STAGE = "new"

#: The kinds of touchpoint a user can log against a contact. ``note`` is the catch-all.
INTERACTION_KINDS: tuple[str, ...] = (
    "note", "email", "call", "message", "meeting", "intro", "submission",
)
DEFAULT_INTERACTION_KIND = "note"


def normalize_stage(stage: str) -> str:
    """The stage if valid, else the default — never raises, so bad input degrades."""
    s = (stage or "").strip().lower()
    return s if s in RECRUITER_STAGES else DEFAULT_STAGE


def normalize_kind(kind: str) -> str:
    k = (kind or "").strip().lower()
    return k if k in INTERACTION_KINDS else DEFAULT_INTERACTION_KIND


class RecruiterInteraction(DomainModel):
    """One logged touchpoint with a recruiter — the "track" half of the record."""

    id: str = Field(default_factory=lambda: new_id("rint_"))
    kind: str = DEFAULT_INTERACTION_KIND  # a value in INTERACTION_KINDS
    note: str = ""
    #: When it happened (defaults to now; a user can backdate a past touchpoint).
    at: datetime = Field(default_factory=utcnow)


class RecruiterContact(DomainModel):
    """A recruiter/referrer/hiring contact the user is tracking."""

    id: str = Field(default_factory=lambda: new_id("rec_"))
    user_id: str
    name: str = ""
    agency: str = ""          # the recruiting firm or employer they work for
    title: str = ""           # e.g. "Technical Recruiter", "Hiring Manager"
    email: str = ""
    phone: str = ""
    linkedin_url: str = ""
    #: What they recruit for — roles, industries, locations; drives search/filter.
    specialties: list[str] = Field(default_factory=list)
    #: How you came into contact (e.g. "LinkedIn", "referral from Sam", "inbound").
    source: str = ""
    stage: str = DEFAULT_STAGE  # a value in RECRUITER_STAGES
    notes: str = ""            # free-form standing notes about the relationship
    #: Postings this recruiter has shared / is representing you for (JobPosting ids).
    job_ids: list[str] = Field(default_factory=list)
    #: The running touchpoint log, most-recent first (the engine keeps it ordered).
    interactions: list[RecruiterInteraction] = Field(default_factory=list)
    #: Derived from the latest interaction (or set directly) — powers "last touched".
    last_contacted_at: Optional[datetime] = None
    #: An optional reminder: when to follow up, and about what.
    follow_up_at: Optional[datetime] = None
    follow_up_note: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def log_interaction(self, interaction: RecruiterInteraction) -> RecruiterInteraction:
        """Append a touchpoint, keep the log most-recent-first, and advance
        ``last_contacted_at`` to the newest interaction time. Returns the interaction."""
        interaction.kind = normalize_kind(interaction.kind)
        self.interactions.append(interaction)
        self.interactions.sort(key=lambda i: i.at, reverse=True)
        newest = self.interactions[0].at
        if self.last_contacted_at is None or newest > self.last_contacted_at:
            self.last_contacted_at = newest
        self.updated_at = utcnow()
        return interaction

    def follow_up_overdue(self, *, now: Optional[datetime] = None) -> bool:
        """Whether a follow-up is set and its time has passed (for the reminder nudge)."""
        if self.follow_up_at is None:
            return False
        return self.follow_up_at <= (now or utcnow())

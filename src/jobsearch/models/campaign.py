"""Campaign — a named, goal-oriented job-search push.

A campaign is a *curation + narrative* layer over the existing auto-apply machinery, not a
new way to submit. It holds:

* a **worklist** (``job_ids``) — the jobs the user has accepted into the push;
* a **scope** (:class:`CampaignScope`) — what "within my scope" means, used to suggest
  additions and to decide which freshly-reaped matches to announce;
* a **suggestion queue** (``suggested_job_ids``) — in-scope matches the assistant has
  surfaced and is asking to add, plus ``declined_job_ids`` so a 'no' is never re-asked;
* an optional **backing grant** (``grant_id``) — when the user turns automation on, the
  campaign owns an :class:`~jobsearch.models.auto_apply.AutoApplyGrant` with ``scope="jobs"``
  bound to the worklist. The grant is the user's standing pre-permission; a run still never
  submits autonomously — it queues each job for per-application approval (or assisted click).

So scope *finds* candidates, the human *curates* the worklist, and automation acts only on
that curated list within the grant's caps.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow

# Campaign lifecycle states.
CAMPAIGN_ACTIVE = "active"
CAMPAIGN_PAUSED = "paused"
CAMPAIGN_ARCHIVED = "archived"


class CampaignScope(DomainModel):
    """What counts as "within scope" for suggesting and announcing jobs. A job qualifies when
    its owner-computed fit is at least ``min_fit`` AND it satisfies every set constraint. When
    no keywords/locations/categories are set, scope falls back to the user's saved preferences
    (relevance) — so a campaign with only a ``min_fit`` means "strong matches to what I want"."""

    min_fit: float = 70.0  # owner fit (0-100) a job must clear to be in scope
    title_keywords: list[str] = Field(default_factory=list)  # any keyword in the title
    locations: list[str] = Field(default_factory=list)       # any substring in the location
    remote: Optional[bool] = None                            # require remote / on-site when set
    categories: list[str] = Field(default_factory=list)      # broad category allow-list


class Campaign(DomainModel):
    """A user's curated, goal-oriented application push."""

    id: str = Field(default_factory=lambda: new_id("camp_"))
    user_id: str
    name: str = ""
    goal: str = ""  # free-text intent, e.g. "Senior backend roles, remote, by March"

    scope: CampaignScope = Field(default_factory=CampaignScope)

    #: Accepted worklist — the jobs automation (when on) acts on.
    job_ids: list[str] = Field(default_factory=list)
    #: In-scope matches surfaced and awaiting the user's add/skip decision.
    suggested_job_ids: list[str] = Field(default_factory=list)
    #: Jobs the user declined — never suggested again.
    declined_job_ids: list[str] = Field(default_factory=list)

    #: Automation: off by default. When on, ``grant_id`` points at the backing
    #: AutoApplyGrant (scope="jobs", job_ids = worklist). The grant NEVER auto-submits —
    #: it queues each job for the user's per-application approval (or assisted click).
    auto_apply: bool = False
    grant_id: str = ""

    status: str = CAMPAIGN_ACTIVE
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    #: Last time the reaping sweep looked for new in-scope matches for this campaign.
    last_swept_at: Optional[datetime] = None

    def touch(self) -> None:
        self.updated_at = utcnow()

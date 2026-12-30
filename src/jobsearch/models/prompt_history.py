"""Per-user recent AI prompts.

The editor's "Ask AI" boxes (compose-bullets, and any other free-text prompt point)
record what the user typed so the box can **restore the last prompt after a reload** and
offer a short **recent-prompts** list — instead of losing the text every refresh.

Keyed by ``user_id`` + ``context`` (which box), newest first, bounded per context so it
can't grow without limit. ``text`` is the prompt the user entered.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow


class PromptEntry(DomainModel):
    id: str = Field(default_factory=lambda: new_id("prm_"))
    user_id: str
    context: str = ""   # which prompt box, e.g. "compose_bullets"
    text: str = ""      # the prompt the user typed
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

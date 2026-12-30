"""Remember a user's recent AI prompts, per prompt box, so the box can restore the last
one after a reload and offer a short recent-prompts list.

A thin persistence layer over the ``prompt_history`` repository. History is bounded per
(user, context) so it can't grow without limit, and an identical prompt is bumped to the
top instead of duplicated.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from jobsearch.models import PromptEntry
from jobsearch.models.common import utcnow
from jobsearch.store import Repository

#: Keep at most this many prompts per (user, context); older ones are pruned on write.
MAX_PER_CONTEXT = 20
#: Cap a single stored prompt so a huge paste can't bloat a row.
TEXT_CAP = 6000
#: Default box when a caller doesn't name one.
DEFAULT_CONTEXT = "compose_bullets"


class PromptHistory:
    def __init__(self, *, repo: Repository[PromptEntry]) -> None:
        self.repo = repo

    # -- write --------------------------------------------------------------
    def record(self, *, user_id: str, context: str, text: str) -> Optional[PromptEntry]:
        """Save a prompt the user entered. Empty text is ignored. An identical prompt that
        already exists is refreshed to newest (no duplicate). Returns the stored entry."""
        text = (text or "").strip()[:TEXT_CAP]
        if not text:
            return None
        context = (context or "").strip() or DEFAULT_CONTEXT
        entries = self._entries(user_id, context)
        now = self._next_ts(entries, utcnow())
        for e in entries:
            if e.text == text:  # bump the existing one to the top instead of duplicating
                e.created_at = now
                e.updated_at = now
                return self.repo.add(e)
        entry = PromptEntry(
            user_id=user_id, context=context, text=text, created_at=now, updated_at=now
        )
        self.repo.add(entry)
        self._prune(user_id, context)
        return entry

    def clear(self, user_id: str, context: str) -> int:
        """Delete this user's saved prompts for one context. Returns the count removed."""
        entries = self._entries(user_id, (context or "").strip() or DEFAULT_CONTEXT)
        for e in entries:
            self.repo.delete(e.id)
        return len(entries)

    # -- read ---------------------------------------------------------------
    def recent(self, user_id: str, context: str, *, limit: int = MAX_PER_CONTEXT) -> list[PromptEntry]:
        entries = self._entries(user_id, (context or "").strip() or DEFAULT_CONTEXT)
        return entries[: max(1, limit)]

    def latest(self, user_id: str, context: str) -> Optional[PromptEntry]:
        entries = self._entries(user_id, (context or "").strip() or DEFAULT_CONTEXT)
        return entries[0] if entries else None

    # -- internals ----------------------------------------------------------
    def _entries(self, user_id: str, context: str) -> list[PromptEntry]:
        """This user's prompts for one context, newest first."""
        rows = [e for e in self.repo.find(user_id=user_id) if e.context == context]
        return sorted(rows, key=lambda e: e.created_at, reverse=True)

    def _next_ts(self, entries: list[PromptEntry], now: datetime) -> datetime:
        """Strictly-monotonic timestamps so ordering is deterministic even within a tick."""
        newest = entries[0].created_at if entries else None
        if newest is not None and newest >= now:
            return newest + timedelta(microseconds=1)
        return now

    def _prune(self, user_id: str, context: str) -> None:
        for stale in self._entries(user_id, context)[MAX_PER_CONTEXT:]:
            self.repo.delete(stale.id)

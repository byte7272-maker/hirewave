"""The Career Evidence Vault — a structured store of the candidate's real facts.

Every :class:`EvidenceItem` carries its **provenance** (where it came from) and its
**verification state** (whether the user has confirmed it). The governing rule — the
reason the vault can be trusted across résumé edits — lives in the ``fingerprint``:
re-extraction upserts by ``(user_id, fingerprint)`` so a confirmed fact stays confirmed
when the résumé is re-parsed, and only a *material* change sends an item back to the
verify queue. Nothing here is ever a secret (it's the user's own résumé content), so the
table is unencrypted and the identity fields are queryable.

This is the A2.1 foundation: the model, the fingerprint, and the identity-field map the
auto-populate engine (A2.2) and the vault API (A2.3) build on.
"""

from __future__ import annotations

import hashlib
import re
from enum import Enum
from typing import Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow


class EvidenceKind(str, Enum):
    employment = "employment"           # a role: company + title + dates
    accomplishment = "accomplishment"   # a quantified achievement bullet
    project = "project"
    skill = "skill"
    certification = "certification"
    education = "education"
    star_story = "star_story"
    screening_answer = "screening_answer"
    preference = "preference"           # salary / location / arrangement


class EvidenceSource(str, Enum):
    resume = "resume"
    linkedin = "linkedin"
    imported = "imported"
    manual = "manual"
    generated_candidate = "generated_candidate"
    user_attested = "user_attested"     # user stated it, or approved a proposed line -> verified=true


class Figure(DomainModel):
    """A quantified claim pulled from a bullet — the thing a reviewer most wants grounded."""

    value: str = ""     # "27%", "$1.2M", "40%", "15"
    unit: str = ""      # "percent" | "usd" | "count" | "years" | ""
    label: str = ""     # "cost reduction", "response-time improvement"
    raw: str = ""       # exact source phrase


class OriginRef(DomainModel):
    """Where in the source document this item was extracted from, stable enough to re-find."""

    doc_type: str = ""
    doc_id: str = ""
    version: Optional[int] = None
    section: str = ""   # experience|education|skills|projects|summary|certifications
    anchor: str = ""    # stable within-section id, e.g. "exp-2-b3"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


#: Figures/standalone numbers, stripped out when a free-text claim is used as its own
#: identity — so editing a bullet's NUMBER ("cut costs 27%" → "cut costs 31%") matches the
#: same claim (→ returns to unverified), instead of minting a brand-new item.
_CLAIM_NUM_RE = re.compile(r"[\$]?\d[\d,]*(?:\.\d+)?\s?[%kmbx×]?", re.I)


def _claim_key(text: str) -> str:
    """Identity form of a free-text claim: normalized, with figures/numbers removed, so the
    SAME claim with a changed number collides (and re-extraction treats it as a material
    edit to re-confirm, not a new fact)."""
    return _norm(_CLAIM_NUM_RE.sub(" ", text or ""))


def evidence_fingerprint(kind: EvidenceKind, *parts: str) -> str:
    """A stable identity hash: ``kind`` + the IDENTITY-bearing fields (not the full prose),
    so a light reword of the same fact isn't seen as a new item.

    The identity fields by kind (what ``parts`` should carry):
    employment → company, title · skill → skill_name · certification/education →
    credential, issuer · screening_answer → question · everything else → text.
    """
    body = "|".join(_norm(p) for p in parts if p)
    return hashlib.sha1(f"{kind.value}|{body}".encode()).hexdigest()[:16]


class EvidenceItem(DomainModel):
    id: str = Field(default_factory=lambda: new_id("ev_"))
    user_id: str = ""
    kind: EvidenceKind
    source: EvidenceSource = EvidenceSource.resume
    text: str = ""
    figures: list[Figure] = Field(default_factory=list)
    # structured specifics (sparse, populated by kind):
    company: str = ""
    title: str = ""
    start: str = ""
    end: str = ""
    skill_name: str = ""
    credential: str = ""
    issuer: str = ""
    question: str = ""
    # verification:
    verified: bool = False
    verified_at: Optional[str] = None
    verified_by: str = ""               # "user"
    origin_ref: OriginRef = Field(default_factory=OriginRef)
    origin_stale: bool = False          # absent from the latest extraction (not deleted)
    fingerprint: str = ""
    created_at: str = Field(default_factory=lambda: utcnow().isoformat())
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())

    def identity_parts(self) -> tuple[str, ...]:
        """The identity-bearing fields for THIS item's kind, in a fixed order — the inputs
        to :func:`evidence_fingerprint`. Keeps the fingerprint recipe in one place so the
        extraction engine (A2.2) and the model can't drift."""
        if self.kind == EvidenceKind.employment:
            return (self.company, self.title)
        if self.kind == EvidenceKind.skill:
            return (self.skill_name or self.text,)
        if self.kind in (EvidenceKind.certification, EvidenceKind.education):
            return (self.credential, self.issuer)
        if self.kind == EvidenceKind.screening_answer:
            return (self.question,)
        # Free-text claims (accomplishment/project/star_story): identity is the claim with
        # its numbers stripped, so a figure edit re-confirms the same item (A2.2) rather
        # than spawning a duplicate.
        return (_claim_key(self.text),)

    def compute_fingerprint(self) -> str:
        """The fingerprint this item should carry, from its kind + identity fields."""
        return evidence_fingerprint(self.kind, *self.identity_parts())

    def with_fingerprint(self) -> "EvidenceItem":
        """Return this item with ``fingerprint`` set from its identity fields (idempotent)."""
        self.fingerprint = self.compute_fingerprint()
        return self

    def mark_verified(self, by: str = "user") -> "EvidenceItem":
        """Stamp this item verified by the user, recording when."""
        self.verified = True
        self.verified_by = by
        self.verified_at = utcnow().isoformat()
        self.updated_at = utcnow().isoformat()
        return self

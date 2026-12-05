"""Career Evidence Vault API (A2.3) — list / add / edit / verify / remove.

Owner-scoped: an item that exists but belongs to someone else is a 403 (not a 404), so
the vault can never be read or mutated across users. Verifying an item is the user's
attestation — it stamps ``verified_at`` — which is the same signal A2.4 generation trusts.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    EvidenceCreate,
    EvidenceGroupOut,
    EvidenceUpdate,
    EvidenceVaultOut,
)
from jobsearch.models import EvidenceItem

router = APIRouter(prefix="/api/v1/evidence", tags=["evidence"])

#: Human labels for the group headers.
_KIND_LABELS = {
    "employment": "Work history",
    "accomplishment": "Accomplishments",
    "project": "Projects",
    "skill": "Skills",
    "certification": "Certifications",
    "education": "Education",
    "star_story": "Stories",
    "screening_answer": "Screening answers",
    "preference": "Preferences",
}


def _owned(item_id: str, user: CurrentUser, state: StateDep) -> EvidenceItem:
    """The item, or 404 if it doesn't exist / 403 if it isn't the caller's."""
    item = state.evidence_engine.get_any(item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "evidence item not found")
    if item.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not your evidence item")
    return item


@router.get("", response_model=EvidenceVaultOut)
def list_evidence(user: CurrentUser, state: StateDep) -> EvidenceVaultOut:
    """The whole vault, grouped by kind (verified first within each group)."""
    groups = [
        EvidenceGroupOut(kind=kind.value, label=_KIND_LABELS.get(kind.value, kind.value), items=items)
        for kind, items in state.evidence_engine.grouped(user.id)
    ]
    all_items = [it for g in groups for it in g.items]
    return EvidenceVaultOut(
        groups=groups,
        total=len(all_items),
        verified=sum(1 for it in all_items if it.verified),
    )


@router.post("", response_model=EvidenceItem, status_code=status.HTTP_201_CREATED)
def add_evidence(body: EvidenceCreate, user: CurrentUser, state: StateDep) -> EvidenceItem:
    """Add a fact by hand (defaults to verified — the user's own statement)."""
    return state.evidence_engine.add_manual(
        user.id,
        kind=body.kind,
        text=body.text,
        figures=body.figures,
        verified=body.verified,
        company=body.company,
        title=body.title,
        start=body.start,
        end=body.end,
        skill_name=body.skill_name,
        credential=body.credential,
        issuer=body.issuer,
        question=body.question,
    )


@router.patch("/{item_id}", response_model=EvidenceItem)
def update_evidence(
    item_id: str, body: EvidenceUpdate, user: CurrentUser, state: StateDep
) -> EvidenceItem:
    """Edit text/figures/structured fields and/or toggle verification. Only sent fields change."""
    item = _owned(item_id, user, state)
    return state.evidence_engine.edit(item, body.model_dump(exclude_unset=True))


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_evidence(item_id: str, user: CurrentUser, state: StateDep) -> None:
    item = _owned(item_id, user, state)
    state.evidence_engine.delete(item.id)

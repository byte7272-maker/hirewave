"""B2 — the receipts API: read the immutable audit trail, verify integrity, void a record.

Owner-scoped and append-only. There is no PUT or DELETE: a receipt is never edited, and a
correction goes through ``POST /receipts/{id}/void`` (which writes a new superseding record).
``/verify`` recomputes the integrity hash + chain so tampering is detectable from the API.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response, status

from jobsearch.api.deps import CurrentUser, StateDep

router = APIRouter(prefix="/api/v1", tags=["receipts"])


def _owned(state, user_id: str, receipt_id: str):
    r = state.receipts.get(receipt_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "receipt not found")
    if r.user_id != user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not your receipt")
    return r


def _view(r) -> dict:
    return r.model_dump(mode="json")


@router.get("/receipts")
def list_receipts(user: CurrentUser, state: StateDep) -> dict:
    """Every receipt for the user, newest first (void records included, for a full trail)."""
    rs = sorted(state.receipts.find(user_id=user.id), key=lambda r: r.created_at, reverse=True)
    return {"receipts": [_view(r) for r in rs], "count": len(rs)}


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: str, user: CurrentUser, state: StateDep) -> dict:
    return _view(_owned(state, user.id, receipt_id))


@router.get("/receipts/{receipt_id}/verify")
def verify_receipt(receipt_id: str, user: CurrentUser, state: StateDep) -> dict:
    """Recompute the integrity hash + chain link — detects any row tampered with after write."""
    r = _owned(state, user.id, receipt_id)
    return state.receipt_engine.verify(r)


@router.get("/receipts/{receipt_id}/documents/{index}")
def download_snapshot(receipt_id: str, index: int, user: CurrentUser, state: StateDep):
    """The EXACT document that was submitted, from its immutable snapshot — so 'what did I
    actually send?' is answerable even after the source résumé changed."""
    r = _owned(state, user.id, receipt_id)
    if index < 0 or index >= len(r.documents):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such document on this receipt")
    doc = r.documents[index]
    if doc.snapshot_ref and state.documents is not None:
        got = state.documents.get(doc.snapshot_ref)
        if got is not None:
            data, content_type = got
            return Response(content=data, media_type=content_type or "application/octet-stream")
    if doc.inline_text:
        return Response(content=doc.inline_text.encode("utf-8"), media_type="text/plain")
    raise HTTPException(status.HTTP_404_NOT_FOUND, "snapshot unavailable")


@router.post("/receipts/{receipt_id}/void")
def void_receipt(receipt_id: str, body: dict, user: CurrentUser, state: StateDep) -> dict:
    """Supersede a receipt with a void record (append-only — the original is never deleted).
    Body: ``{reason}``. Returns the void record and the back-linked original."""
    r = _owned(state, user.id, receipt_id)
    reason = str((body or {}).get("reason", "")).strip() or "correction"
    void = state.receipt_engine.void(r, reason=reason, by="user")
    return {"void": _view(void), "original": _view(state.receipts.get(r.id))}


@router.get("/applications/{application_id}/receipt")
def application_receipt(application_id: str, user: CurrentUser, state: StateDep) -> dict:
    """The current (non-void) receipt for an application — what the application detail view
    shows: where it came from, what was sent, which rule authorized it, and the claims."""
    r = state.receipt_engine.for_application(user.id, application_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no receipt for this application")
    return _view(r)

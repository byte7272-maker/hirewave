"""B2 — the receipt engine: write, verify, and void immutable application receipts.

The engine owns the five mechanics that make a receipt a receipt rather than a log line:

1. **Snapshot** — :meth:`snapshot_doc` hashes the exact submitted text/bytes (sha256) and
   copies them into the DocumentStore under a content-addressed, immutable key. Editing the
   source résumé later cannot change what the receipt points at.
2. **Hash chain** — :meth:`record` stamps ``integrity_hash`` over the canonical payload and
   ``prev_hash`` = the user's previous receipt's hash, so any later tampering is detectable.
3. **Invariant enforcement** — a still-``proposed`` claim can never reach a receipt (it was
   routed to the approval queue first); a ``delegated`` receipt must have
   ``unverified_claim_count == 0``. Both are enforced here, raising rather than writing.
4. **Dedup guard** — :meth:`is_duplicate_submission` blocks a repeat submission of identical
   content to the same job within a window (the Authority "never submit duplicates" rule).
5. **Void, not edit** — :meth:`void` writes a new record that supersedes the original; the
   original is never mutated (only back-linked).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Iterable, Optional

from jobsearch.models.common import utcnow
from jobsearch.models.receipt import (
    AnswerRecord,
    ApplicationReceipt,
    ProvenanceRecord,
    ReceiptAuthorization,
    SubmittedDoc,
)

#: Payload fields NOT covered by ``integrity_hash`` — the hash itself, and the back-link that
#: a LATER void stamps onto an already-written original (so stamping it can't break the hash).
_HASH_EXCLUDE = {"integrity_hash", "voided_by_id"}

#: Inline a snapshot's text in the receipt only when it's small; larger docs live solely in
#: the DocumentStore under ``snapshot_ref``.
_INLINE_MAX = 20_000


class ReceiptInvariantError(ValueError):
    """A submission that would violate a receipt invariant (a proposed claim reached the
    receipt, or a delegated receipt carried an unverified claim). The caller must route the
    application to the approval queue instead of writing a 'submitted' receipt."""


@dataclass
class DuplicateCheck:
    is_duplicate: bool
    receipt_id: str = ""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(receipt: ApplicationReceipt) -> bytes:
    """Deterministic bytes for hashing: the receipt as JSON with the hash/back-link fields
    removed and keys sorted, so the same content always hashes the same."""
    payload = receipt.model_dump(mode="json")
    for k in _HASH_EXCLUDE:
        payload.pop(k, None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _submission_hash(documents: Iterable[SubmittedDoc], answers: Iterable[AnswerRecord]) -> str:
    """A stable fingerprint of WHAT was submitted (doc content-hashes + answer text), for the
    duplicate guard — independent of timestamps or ids."""
    docs = sorted(d.content_hash for d in documents if d.content_hash)
    qa = sorted(f"{a.question}\u0000{a.answer}" for a in answers)
    return _sha256(json.dumps([docs, qa], separators=(",", ":")).encode("utf-8"))


class ReceiptEngine:
    def __init__(self, *, repo, documents=None) -> None:
        self.repo = repo
        self.documents = documents  # a DocumentStore (put/get); optional for pure-text tests

    # -- snapshotting -------------------------------------------------------
    def snapshot_doc(self, *, doc_type: str, doc_id: str, version: int, title: str,
                     format: str = "markdown", text: Optional[str] = None,
                     data: Optional[bytes] = None, content_type: str = "text/markdown"
                     ) -> SubmittedDoc:
        """Hash the exact submitted content and store an immutable copy. Pass ``text`` for a
        rendered document or ``data`` for raw bytes (e.g. an uploaded PDF)."""
        if data is None:
            data = (text or "").encode("utf-8")
        content_hash = _sha256(data)
        ref = ""
        if self.documents is not None:
            ref = f"receipt-snapshot:{content_hash}"
            try:
                self.documents.put(ref, data, content_type=content_type)
            except Exception:  # noqa: BLE001 — a storage hiccup still leaves a hashed record
                ref = ""
        inline = text if (text is not None and len(text) <= _INLINE_MAX) else ""
        return SubmittedDoc(doc_type=doc_type, doc_id=doc_id, version=version, title=title,
                            format=format, content_hash=content_hash, snapshot_ref=ref,
                            inline_text=inline)

    # -- the duplicate guard ------------------------------------------------
    def is_duplicate_submission(self, user_id: str, job_id: str,
                                documents: list[SubmittedDoc], answers: list[AnswerRecord],
                                *, window_hours: int = 72) -> DuplicateCheck:
        """True when a prior SUBMITTED receipt for the same (user, job) carried identical
        content within the window. Run this BEFORE submitting."""
        fp = _submission_hash(documents, answers)
        cutoff = utcnow() - timedelta(hours=window_hours)
        for r in self.repo.find(user_id=user_id):
            if r.job_id != job_id or r.delivery_status != "submitted" or r.voided_by_id:
                continue
            try:
                when = utcnow() if not r.submitted_at else _parse(r.submitted_at)
            except Exception:  # noqa: BLE001
                when = utcnow()
            if when < cutoff:
                continue
            if _submission_hash(r.documents, r.answers) == fp:
                return DuplicateCheck(True, r.id)
        return DuplicateCheck(False)

    # -- the write ----------------------------------------------------------
    def record(self, *, user_id: str, application_id: str, job_id: str, job_title: str,
               company: str, channel: str, delivery_status: str, delivery_detail: str = "",
               provenance: ProvenanceRecord, documents: list[SubmittedDoc],
               answers: list[AnswerRecord], authorization: ReceiptAuthorization,
               delegated: bool = False) -> ApplicationReceipt:
        """Assemble, enforce the invariants, chain, and persist one receipt.

        Raises :class:`ReceiptInvariantError` when a ``proposed`` claim reached the receipt,
        or when a delegated submission carried an unverified (``needs_check``) claim — the
        caller routes the application to the approval queue instead."""
        proposed = [a for a in answers if a.status == "proposed"]
        if proposed:
            raise ReceiptInvariantError(
                f"{len(proposed)} proposed claim(s) reached the receipt — route to the "
                "approval queue first (only sourced/attested claims may be submitted)")
        unverified = sum(1 for a in answers if a.status == "needs_check")
        if delegated and unverified:
            raise ReceiptInvariantError(
                f"a delegated submission carried {unverified} unverified claim(s) — it must "
                "escalate to a live approval (unverified_claim_count must be 0)")

        evidence_ids: list[str] = []
        for a in answers:
            for eid in a.evidence_ids:
                if eid not in evidence_ids:
                    evidence_ids.append(eid)

        receipt = ApplicationReceipt(
            user_id=user_id, application_id=application_id, job_id=job_id,
            job_title=job_title, company=company, channel=channel,
            delivery_status=delivery_status, delivery_detail=delivery_detail,
            provenance=provenance, documents=list(documents), answers=list(answers),
            authorization=authorization, evidence_ids=evidence_ids,
            all_claims_supported=True, unverified_claim_count=unverified,
            prev_hash=self._latest_hash(user_id),
        )
        receipt.integrity_hash = _sha256(_canonical(receipt))
        self.repo.add(receipt)
        return receipt

    # -- verify + void ------------------------------------------------------
    def verify(self, receipt: ApplicationReceipt) -> dict:
        """Recompute the integrity hash and check the chain link to the prior receipt.
        Returns ``{ok, integrity_ok, chain_ok, reason}``."""
        recomputed = _sha256(_canonical(receipt))
        integrity_ok = (recomputed == receipt.integrity_hash)
        chain_ok = True
        reason = ""
        if not integrity_ok:
            reason = "integrity hash mismatch — the record was altered after it was written"
        else:
            prior = [r for r in self.repo.find(user_id=receipt.user_id)
                     if r.id != receipt.id and _parse(r.created_at) < _parse(receipt.created_at)]
            if prior:
                prior.sort(key=lambda r: r.created_at)
                expected = prior[-1].integrity_hash
                if receipt.prev_hash and receipt.prev_hash != expected:
                    chain_ok = False
                    reason = "chain break — prev_hash doesn't match the preceding receipt"
        return {"ok": integrity_ok and chain_ok, "integrity_ok": integrity_ok,
                "chain_ok": chain_ok, "reason": reason}

    def void(self, receipt: ApplicationReceipt, *, reason: str, by: str = "user"
             ) -> ApplicationReceipt:
        """Supersede a receipt with a new ``void`` record (append-only — the original is never
        edited, only back-linked). Returns the void record."""
        void = ApplicationReceipt(
            user_id=receipt.user_id, application_id=receipt.application_id,
            job_id=receipt.job_id, job_title=receipt.job_title, company=receipt.company,
            channel=receipt.channel, delivery_status="voided",
            delivery_detail=f"voided by {by}: {reason}",
            provenance=receipt.provenance, documents=receipt.documents, answers=receipt.answers,
            authorization=receipt.authorization, evidence_ids=receipt.evidence_ids,
            all_claims_supported=receipt.all_claims_supported,
            unverified_claim_count=receipt.unverified_claim_count,
            voids_receipt_id=receipt.id, void_reason=reason,
            prev_hash=self._latest_hash(receipt.user_id),
        )
        void.integrity_hash = _sha256(_canonical(void))
        self.repo.add(void)
        # Back-link the original (a metadata pointer, excluded from its integrity hash).
        receipt.voided_by_id = void.id
        self.repo.add(receipt)
        return void

    # -- helpers ------------------------------------------------------------
    def _latest_hash(self, user_id: str) -> str:
        rs = list(self.repo.find(user_id=user_id))
        if not rs:
            return ""
        rs.sort(key=lambda r: r.created_at)
        return rs[-1].integrity_hash

    def for_application(self, user_id: str, application_id: str) -> Optional[ApplicationReceipt]:
        """The most recent non-void receipt for an application (what the UI shows)."""
        rs = [r for r in self.repo.find(user_id=user_id)
              if r.application_id == application_id and r.delivery_status != "voided"
              and not r.voided_by_id]
        rs.sort(key=lambda r: r.created_at, reverse=True)
        return rs[0] if rs else None


def _parse(iso: str):
    from datetime import datetime
    return datetime.fromisoformat(iso) if iso else utcnow()

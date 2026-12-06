"""B2 — the application receipt: an immutable, tamper-evident record of exactly what was
submitted, why it was allowed, and what verified facts backed every claim.

Not a log line — an enforced contract, and the downstream join of A2.4's citations and A3's
authority. The five mechanics that make it a receipt (see the engine):

* **Snapshot, don't reference** — ``content_hash`` is the sha256 of the exact submitted
  text/bytes; ``snapshot_ref`` copies the doc into the DocumentStore under an immutable key,
  so deleting or editing the source résumé later never alters the receipt.
* **Append-only + tamper-evident** — ``integrity_hash`` over the canonical payload (hash
  fields excluded), ``prev_hash`` chains receipts per user; corrections are new ``void``
  records, never edits.
* **It enforces the invariant** — ``all_claims_supported`` must be true; a delegated receipt
  has ``unverified_claim_count == 0``.
* **Assembled from existing flows** — provenance ← posting + verification + fit-brief;
  documents ← approved résumé/cover + hash + snapshot; answers ← A2.4 AttributedLines;
  authorization ← the approval event.
* **The outcome join key** — ``receipt_id`` is what later response/interview/offer events
  attach to (Phase D).
"""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow


class SubmittedDoc(DomainModel):
    """One document exactly as it was submitted — hashed and snapshotted, never referenced."""
    doc_type: str = ""            # "resume" | "cover_letter"
    doc_id: str = ""
    version: int = 0
    title: str = ""
    format: str = ""              # "markdown" | "pdf" | …
    content_hash: str = ""        # sha256 of the EXACT submitted bytes/text
    snapshot_ref: str = ""        # immutable DocumentStore key (small text may also inline)
    inline_text: str = ""         # optional inline copy for small text docs


class AnswerRecord(DomainModel):
    """One screening/application answer with the evidence behind it and its claim status."""
    question: str = ""
    answer: str = ""
    source: str = ""              # "vault_approved_answer" | "generated" | "user_typed"
    evidence_ids: list[str] = Field(default_factory=list)
    status: str = ""              # "sourced" | "needs_check"  (never a bare "proposed")


class ReceiptAuthorization(DomainModel):
    """Why this submission was allowed — the A3 authority decision, captured in full.

    (Named distinctly from the A3 :class:`AuthorizationDecision` so the two never collide:
    that one is the live gate decision; this is its immutable record on the receipt.)"""
    mode: str = "user_approved"   # "user_approved" | "delegated"
    approved_by: str = ""         # "user" | "rule"
    rule_id: str = ""
    rule_summary: str = ""
    confidence: Optional[float] = None
    consent_scopes: list[str] = Field(default_factory=list)   # AUTOMATION_SCOPES in force
    escalated: bool = False       # a delegated run that fell back to a live approval
    approved_at: str = ""


class ProvenanceRecord(DomainModel):
    """Where the opportunity came from and how real/fitting it looked at submit time."""
    source: str = ""              # board / platform
    source_url: str = ""
    discovered_via: str = ""      # search | alert | monitor | manual
    trust: Optional[int] = None
    trust_signals: list[str] = Field(default_factory=list)
    jd_captured: bool = False     # a real JD was read (not title-only)
    match_score: Optional[int] = None
    readiness: Optional[int] = None


class ApplicationReceipt(DomainModel):
    """The immutable record written once per submission attempt (success OR fallback/failure).

    Never updated or deleted; a correction is a separate ``void`` receipt that references this
    one. ``integrity_hash`` + ``prev_hash`` make tampering detectable (see the engine's
    ``verify``)."""
    id: str = Field(default_factory=lambda: new_id("rcpt_"))
    user_id: str = ""
    application_id: str = ""
    job_id: str = ""
    job_title: str = ""
    company: str = ""
    submitted_at: str = Field(default_factory=lambda: utcnow().isoformat())
    channel: str = ""             # "email" | "linkedin_browser" | "greenhouse" | "manual_handoff"
    delivery_status: str = ""     # "submitted" | "queued" | "manual_fallback" | "failed"
    delivery_detail: str = ""

    provenance: ProvenanceRecord = Field(default_factory=ProvenanceRecord)
    documents: list[SubmittedDoc] = Field(default_factory=list)
    answers: list[AnswerRecord] = Field(default_factory=list)
    authorization: ReceiptAuthorization = Field(default_factory=ReceiptAuthorization)

    evidence_ids: list[str] = Field(default_factory=list)   # union across docs + answers
    all_claims_supported: bool = True      # no "unsupported" (proposed) line was submitted
    unverified_claim_count: int = 0        # must be 0 for a delegated submission

    # Tamper-evidence.
    integrity_hash: str = ""               # sha256 over the canonical payload (hash fields out)
    prev_hash: str = ""                    # the previous receipt's integrity_hash, per user

    # Void chain — a correction references the original; the original is never mutated.
    voids_receipt_id: str = ""             # set on a void record -> the receipt it supersedes
    voided_by_id: str = ""                 # set on the original when a later void points at it
    void_reason: str = ""

    created_at: str = Field(default_factory=lambda: utcnow().isoformat())

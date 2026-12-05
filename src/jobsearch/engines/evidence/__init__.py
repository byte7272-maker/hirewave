"""Engine — the Career Evidence Vault (A2): extract the candidate's real facts from
their own documents and keep them deduped, with verifications preserved across edits."""

from jobsearch.engines.evidence.citation import (
    accept_line,
    all_sourced,
    attribute_lines,
    line_figures,
    retrieve_evidence,
    split_sentences,
    unsourced_claims,
    verify_line,
)
from jobsearch.engines.evidence.engine import EvidenceEngine, EvidenceSyncResult

__all__ = [
    "EvidenceEngine",
    "EvidenceSyncResult",
    "accept_line",
    "all_sourced",
    "attribute_lines",
    "line_figures",
    "retrieve_evidence",
    "split_sentences",
    "unsourced_claims",
    "verify_line",
]

"""Engine — the Career Evidence Vault (A2): extract the candidate's real facts from
their own documents and keep them deduped, with verifications preserved across edits."""

from jobsearch.engines.evidence.engine import EvidenceEngine, EvidenceSyncResult

__all__ = ["EvidenceEngine", "EvidenceSyncResult"]

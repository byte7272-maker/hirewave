"""Engine 3 — Job Matching (semantic + weighted scoring + feedback learning)."""

from jobsearch.engines.matching.engine import MatchingEngine
from jobsearch.engines.matching.feedback import FeedbackSignal, FeedbackStore
from jobsearch.engines.matching.scoring import (
    MatchBreakdown,
    MatchReason,
    MatchResult,
    MatchWeights,
    FreshnessSignal,
    ReadinessResult,
    RecommendationResult,
    TrustResult,
    explain_match,
    freshness_signal,
    readiness_score,
    recommend,
    trust_score,
)

__all__ = [
    "FeedbackSignal",
    "FeedbackStore",
    "FreshnessSignal",
    "MatchBreakdown",
    "MatchReason",
    "MatchResult",
    "MatchWeights",
    "MatchingEngine",
    "ReadinessResult",
    "RecommendationResult",
    "TrustResult",
    "explain_match",
    "freshness_signal",
    "readiness_score",
    "recommend",
    "trust_score",
]

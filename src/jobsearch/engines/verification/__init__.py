"""Engine 4 — Authenticity Verification (fraud scoring for job postings)."""

from jobsearch.engines.verification.engine import (
    VerificationContext,
    VerificationEngine,
)
from jobsearch.engines.verification.registry import (
    DomainAge,
    LegalEntity,
    RegistryReport,
    SecFiler,
    check_company_registry,
    clear_sec_cache,
    domain_age,
    get_or_check_registry,
    gleif_lei_lookup,
    sec_edgar_lookup,
)
from jobsearch.engines.verification.reputation import (
    PublicRating,
    Recognition,
    ReputationReport,
    check_company_reputation,
    clear_seed_cache,
    get_or_check_reputation,
    google_place_rating,
    recognitions_for,
)
from jobsearch.engines.verification.labor import (
    LaborRecord,
    LaborReport,
    check_company_labor,
    get_or_check_labor,
    osha_lookup,
)
from jobsearch.engines.verification.signals import SignalHit

__all__ = [
    "SignalHit",
    "VerificationContext",
    "VerificationEngine",
    "DomainAge",
    "LegalEntity",
    "RegistryReport",
    "SecFiler",
    "check_company_registry",
    "clear_sec_cache",
    "domain_age",
    "get_or_check_registry",
    "gleif_lei_lookup",
    "sec_edgar_lookup",
    "PublicRating",
    "Recognition",
    "ReputationReport",
    "check_company_reputation",
    "clear_seed_cache",
    "get_or_check_reputation",
    "google_place_rating",
    "recognitions_for",
    "LaborRecord",
    "LaborReport",
    "check_company_labor",
    "get_or_check_labor",
    "osha_lookup",
]

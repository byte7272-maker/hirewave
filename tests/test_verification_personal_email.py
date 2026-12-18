"""Phase-1 completion: the personal-email / off-domain recruiter signal.

Inspects the structured ``application_email`` against the company domain — a free webmail
address or a domain mismatch is a classic job-scam tell.
"""

from __future__ import annotations

from jobsearch.engines.verification import VerificationEngine
from jobsearch.engines.verification.signals import personal_email_recruiter_signal
from jobsearch.models import JobPosting
from jobsearch.models.job import VerificationFlag


def _job(**kw) -> JobPosting:
    base = dict(title="Analyst", company="Acme Corp", company_domain="acme.com",
                description="A normal role with clear responsibilities and requirements listed.",
                url="https://acme.com/jobs/1")
    base.update(kw)
    return JobPosting(**base)


def test_free_webmail_application_email_fires():
    hit = personal_email_recruiter_signal(_job(application_email="acme.hr.2026@gmail.com"))
    assert hit is not None and hit.flag == VerificationFlag.PERSONAL_EMAIL_RECRUITER
    assert hit.penalty == 25


def test_mismatched_domain_fires_lower():
    hit = personal_email_recruiter_signal(_job(application_email="jobs@totally-different.net"))
    assert hit is not None and hit.penalty == 15


def test_matching_company_domain_does_not_fire():
    assert personal_email_recruiter_signal(_job(application_email="jobs@acme.com")) is None


def test_subdomain_of_company_does_not_fire():
    assert personal_email_recruiter_signal(_job(application_email="careers@jobs.acme.com")) is None


def test_no_application_email_does_not_fire():
    assert personal_email_recruiter_signal(_job(application_email="")) is None


def test_mismatch_not_flagged_when_company_domain_unknown():
    # No company domain to compare against — a corporate-looking address isn't a mismatch tell.
    assert personal_email_recruiter_signal(
        _job(company_domain="", application_email="jobs@acme-careers.net")) is None


def test_engine_flags_free_webmail_and_lowers_score():
    legit = VerificationEngine().verify(_job(application_email="jobs@acme.com"))
    scam = VerificationEngine().verify(_job(application_email="acme.jobs@gmail.com"))
    assert VerificationFlag.PERSONAL_EMAIL_RECRUITER in scam.flags
    assert VerificationFlag.PERSONAL_EMAIL_RECRUITER not in legit.flags
    assert scam.authenticity_score < legit.authenticity_score

from jobsearch.engines.generation import GenerationEngine, Tone, extract_keywords
from jobsearch.engines.generation.ats import (
    effective_requirements,
    requirement_coverage,
    requirement_keywords,
)


def test_extract_keywords_finds_tech_terms():
    kws = extract_keywords("Build Python microservices with FastAPI and PostgreSQL on AWS")
    assert "python" in kws
    assert "fastapi" in kws
    assert "postgresql" in kws


def test_requirement_keywords_keeps_short_reqs_verbatim_and_mines_sentences():
    reqs = [
        "Python",                                                   # keyword-sized -> verbatim
        "Rust",
        "5+ years of experience with Python and Kubernetes",        # sentence -> concrete skills
        "Ability to thrive in a fast-paced environment",            # soft -> no hard keyword
    ]
    kws = requirement_keywords(reqs)
    assert "Python" in kws and "Rust" in kws                        # verbatim short reqs kept
    assert "Kubernetes" in kws                                      # mined from the sentence
    assert kws.count("Python") == 1                                 # de-duped (sentence + short)
    # the soft requirement contributes nothing matchable
    assert not any("thrive" in k.lower() or "fast-paced" in k.lower() for k in kws)


def test_requirement_coverage_scores_sentence_requirements():
    resume = "- Led backend services in Python\n- Shipped on Kubernetes clusters"
    # a whole-sentence requirement used to score ~0 (never a substring); now it's skill-matched
    cov, missing = requirement_coverage(
        resume, ["5+ years building Python services on Kubernetes", "Rust"])
    assert cov > 0                                                  # Python + Kubernetes credited
    assert "Rust" in missing                                        # the genuinely-absent skill
    # case-insensitive match but display casing preserved in `missing`
    assert "python" not in [m.lower() for m in missing]


def test_requirement_coverage_empty_when_no_concrete_requirements():
    assert requirement_coverage("anything", []) == (100.0, [])
    assert requirement_coverage("anything", ["Strong communication and teamwork abilities"])[0] == 100.0


def test_effective_requirements_falls_back_to_description():
    # usable requirements → kept as-is
    reqs = ["Python", "Kubernetes"]
    assert effective_requirements(reqs, "any description") == reqs
    # no usable requirements → mine concrete skills from the description
    mined = effective_requirements([], "We run Python microservices on Kubernetes and AWS.")
    assert "Python" in mined and "Kubernetes" in mined and "AWS" in mined
    # soft requirements that name no concrete skill also fall back to the description
    soft = effective_requirements(["Thrive in a fast-paced team"], "Docker and Terraform daily.")
    assert "Docker" in soft and "Terraform" in soft
    # nothing to go on → empty (no fabricated gap)
    assert effective_requirements([], "") == []


def test_generate_resume_is_tailored_and_scored(profile, matching_job):
    engine = GenerationEngine()  # mock LLM offline
    resume = engine.generate_resume(profile, matching_job, tone=Tone.PROFESSIONAL)

    assert resume.user_id == profile.user_id
    assert resume.job_posting_id == matching_job.id
    assert resume.generated_content.summary  # LLM produced a summary
    assert resume.rendered_text
    # High ATS coverage since the profile matches the job closely.
    assert resume.ats_score is not None and resume.ats_score >= 60
    # Prioritized skills put job-relevant skills first.
    assert resume.generated_content.skills[0].lower() in matching_job.to_matching_text().lower()
    # Human-in-the-loop gate: not approved on creation.
    assert resume.approved is False


def test_generate_cover_letter(profile, matching_job):
    engine = GenerationEngine()
    resume = engine.generate_resume(profile, matching_job)
    cl = engine.generate_cover_letter(profile, matching_job, resume=resume)
    assert cl.job_posting_id == matching_job.id
    assert cl.resume_id == resume.id
    assert matching_job.company.lower() in cl.content.lower()
    assert cl.approved is False


def test_generate_cover_letter_grounds_in_resume_when_profile_empty():
    """Regression: the generator must feed the résumé's real text into the prompt.
    With an empty profile and an empty job description, the old code sent nothing
    to ground on and the model returned a placeholder draft."""
    from jobsearch.llm.base import LLMProvider
    from jobsearch.models import JobPosting, Resume, UserProfile

    captured = {}

    class SpyLLM(LLMProvider):
        name = "spy"

        def complete(self, prompt, *, system=None, temperature=0.4, max_tokens=1500):
            captured["prompt"] = prompt
            captured["system"] = system
            return "Dear Hiring Manager, ..."

    engine = GenerationEngine(llm=SpyLLM())
    profile = UserProfile(user_id="u1")  # empty: no headline/skills
    job = JobPosting(title="SRE", company="Initech", description="")  # no description
    resume = Resume(
        user_id="u1",
        rendered_text="Led a ZXQWOps platform migration saving 40% in cloud costs.",
    )
    cl = engine.generate_cover_letter(profile, job, resume=resume)

    # The résumé's distinctive content reaches the prompt...
    assert "ZXQWOps" in captured["prompt"]
    # ...and the system prompt forbids placeholder output.
    assert "placeholder" in captured["system"].lower()
    assert cl.resume_id == resume.id


def test_approval_gate_helper(profile, matching_job):
    engine = GenerationEngine()
    resume = engine.generate_resume(profile, matching_job)
    engine.approve(resume)
    assert resume.approved is True


def test_missing_keywords_surface_gaps(profile, matching_job):
    engine = GenerationEngine()
    resume = engine.generate_resume(profile, matching_job)
    gaps = engine.missing_ats_keywords(resume, matching_job)
    assert isinstance(gaps, list)

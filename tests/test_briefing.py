"""A4.1/A4.2 — the Daily Briefing builder + the recommendation line.

Pure-function coverage of the chief-of-staff framing: the buckets reconcile with the
matches handed in, "verified" means a checkable, clean trust, and the one recommendation
is always concrete and grounded in the pipeline (never a bare platitude), across the
empty, preferences-missing, approval-waiting, ready-to-apply, verify-gated, and
strong-fit states."""

from __future__ import annotations

from jobsearch.engines.briefing import (
    BriefMatch, build_briefing, next_step, recommendation_line,
)


# --- the structured next move: the line and its runnable action never diverge --------
def test_next_step_apply_carries_a_runnable_action_and_focus():
    m = BriefMatch(job_id="j1", title="Data Engineer", company="Acme", score=82,
                   recommendation="apply")
    kw = dict(matches=[m], ready_to_apply=[m], needs_verify=0, pending_approval=0,
              needs_preferences=False, has_resume=True, strong=[m])
    ns = next_step(**kw)
    assert ns.kind == "apply" and not ns.is_blocker
    assert ns.action == {"intent": "start_playbook",
                         "slots": {"playbook": "apply_job", "job_id": "j1"}}
    assert ns.focus == "Data Engineer"
    # the spoken line is byte-identical to recommendation_line (one source of truth)
    assert ns.recommendation == recommendation_line(**kw)


def test_next_step_preferences_and_resume_are_blockers():
    pref = next_step(matches=[], ready_to_apply=[], needs_verify=0, pending_approval=0,
                     needs_preferences=True, has_resume=False, strong=[])
    assert pref.kind == "preferences" and pref.is_blocker
    assert pref.action == {"intent": "navigate", "slots": {"section": "onboarding"}}
    res = next_step(matches=[], ready_to_apply=[], needs_verify=0, pending_approval=0,
                    needs_preferences=False, has_resume=False, strong=[])
    assert res.kind == "resume" and res.is_blocker
    assert res.action == {"intent": "navigate", "slots": {"section": "documents"}}


def test_next_step_prep_targets_the_lead_with_tailor():
    m = BriefMatch(job_id="j9", title="IT Director", company="Globex", score=90,
                   recommendation="prep")
    ns = next_step(matches=[m], ready_to_apply=[], needs_verify=0, pending_approval=0,
                   needs_preferences=False, has_resume=True, strong=[m])
    assert ns.kind == "prep" and ns.focus == "IT Director"
    assert ns.action["slots"]["playbook"] == "tailor" and ns.action["slots"]["job_id"] == "j9"


def test_build_briefing_carries_the_structured_next_step():
    m = BriefMatch(job_id="j1", title="X", company="Y", score=90, recommendation="prep")
    out = build_briefing(matches=[m], applications={"total": 0}, needs_preferences=False,
                         has_resume=True)
    ns = out["next_step"]
    assert ns["recommendation"] == out["recommendation"]  # the brief's line IS the next step
    assert ns["kind"] == "prep" and ns["focus"] == "X"
    assert ns["action"]["slots"]["playbook"] == "tailor"
    assert ns["is_blocker"] is False


def _m(**kw) -> BriefMatch:
    base = dict(job_id="j", title="Staff Engineer", company="Globex", score=85,
                recommendation="apply", trust=80, trust_confidence=0.8, readiness=75)
    base.update(kw)
    return BriefMatch(**base)


def test_empty_account_gets_a_guiding_brief_not_zeros():
    out = build_briefing(matches=[], applications={"total": 0}, needs_preferences=True,
                         has_resume=False)
    assert out["empty_state"] is True
    assert out["strong_matches"] == 0 and out["ready_to_apply"] == 0
    # the recommendation guides rather than stating nothing
    assert "preferences" in out["recommendation"].lower()
    assert out["needs_you"] and out["needs_you"][0]["kind"] == "preferences"


def test_buckets_reconcile_with_the_matches():
    matches = [
        _m(score=88, recommendation="apply", is_new=True),
        _m(score=82, recommendation="apply"),
        _m(score=70, recommendation="prep"),
        _m(score=50, recommendation="verify", trust=30, trust_confidence=0.9),
        _m(score=30, recommendation="skip"),
    ]
    out = build_briefing(matches=matches, applications={"total": 0},
                         needs_preferences=False, has_resume=True, strong_fit=80)
    assert out["strong_matches"] == 2          # 88, 82
    assert out["ready_to_apply"] == 2          # two "apply"
    assert out["prep"] == 1 and out["needs_verify"] == 1 and out["set_aside"] == 1
    assert out["new_opportunities"] == 1
    # verified = checkable + clean trust, independent of fit — only the low-trust (30) verify
    # match is excluded; the low-fit "skip" match is still a real, verified posting.
    assert out["verified"] == 4


def test_verified_excludes_low_confidence_or_low_trust():
    matches = [
        _m(trust=80, trust_confidence=0.3),    # confidence too low
        _m(trust=40, trust_confidence=0.9),    # trust too low
        _m(trust=None, trust_confidence=None),  # unknowable
        _m(trust=75, trust_confidence=0.6),    # counts
    ]
    out = build_briefing(matches=matches, applications={"total": 0},
                         needs_preferences=False, has_resume=True)
    assert out["verified"] == 1


def test_recommendation_prioritizes_the_approval_queue():
    line = recommendation_line(
        matches=[_m()], ready_to_apply=[_m()], needs_verify=0, pending_approval=3,
        needs_preferences=False, has_resume=True, strong=[_m()])
    assert "3 applications ready for your approval" in line


def test_recommendation_names_the_dominant_ready_theme():
    ready = [_m(seniority="Director"), _m(seniority="Director"), _m(seniority="Senior")]
    line = recommendation_line(
        matches=ready, ready_to_apply=ready, needs_verify=0, pending_approval=0,
        needs_preferences=False, has_resume=True, strong=ready)
    assert "Director" in line and "ready to apply" in line


def test_recommendation_falls_to_verify_then_strong_then_best():
    # a verify gate with nothing ready
    verify_line = recommendation_line(
        matches=[_m(recommendation="verify")], ready_to_apply=[], needs_verify=2,
        pending_approval=0, needs_preferences=False, has_resume=True, strong=[])
    assert "legitimacy check" in verify_line
    # strong but not ready → prep the lead
    strong = [_m(score=84, recommendation="prep", seniority="")]
    strong_line = recommendation_line(
        matches=strong, ready_to_apply=[], needs_verify=0, pending_approval=0,
        needs_preferences=False, has_resume=True, strong=strong)
    assert "prep" in strong_line.lower() and "Globex" in strong_line


def test_learned_insight_supersedes_the_heuristic():
    line = recommendation_line(
        matches=[_m()], ready_to_apply=[_m()], needs_verify=0, pending_approval=5,
        needs_preferences=True, has_resume=True, strong=[_m()],
        learned="Your Director-level infra applications convert 3x — do more of those.")
    assert line.startswith("Your Director-level infra")


def test_applications_block_surfaces_ready_for_approval():
    out = build_briefing(
        matches=[], has_resume=True, needs_preferences=False,
        applications={"total": 4, "pending_approval": 2, "submitted": 1, "interviewing": 1})
    assert out["applications"]["ready_for_approval"] == 2
    assert out["applications"]["submitted"] == 1 and out["applications"]["interviewing"] == 1
    assert out["empty_state"] is False         # has applications
    assert any(n["kind"] == "approval" and n["count"] == 2 for n in out["needs_you"])


def test_pipeline_hygiene_counts_passthrough():
    out = build_briefing(matches=[], applications={"total": 0}, needs_preferences=False,
                         has_resume=True, duplicates_removed=5, stale_hidden=3)
    assert out["pipeline"] == {"duplicates_removed": 5, "stale_hidden": 3}

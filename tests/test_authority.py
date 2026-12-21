"""A3.1 — the action catalog, tier resolution, and delegation authorization.

The invariants that make the Authority Profile a real control: a user can only tighten a
rule (never loosen below its floor), a locked invariant can't be changed, blanket
auto-submit is impossible (submit has no 'may'), and delegation only ever authorizes an
ask-floor action via a bounded, matching rule.
"""

from __future__ import annotations

import pytest

from jobsearch.engines.authority import (
    ACTION_CATALOG,
    CATALOG_BY_KEY,
    authorize,
    can_delegate,
    default_authority_profile,
    effective_tier,
    gate,
    intent_action_key,
    policy_coverage,
    validate_override,
)
from jobsearch.models import ActionTier, AuthorityProfile, DelegationRule
from jobsearch.persistence import SqlRepository, build_engine, create_schema
from jobsearch.persistence.tables import SPECS


def test_catalog_covers_every_gating_policy_category():
    # The drift guard: every require_human_only_for category (minus UI affordances) maps to
    # a catalog entry with an ask-or-stricter floor.
    mapping = policy_coverage()
    assert mapping["submit_on_external_site"] == "submit_application"
    assert mapping["authorize_task_on_external_site"] == "authorize_external_task"
    assert mapping["file_move"] == "file_move" and mapping["file_delete"] == "file_delete"


def test_submit_has_no_may_floor_so_blanket_autosubmit_is_impossible():
    for key in ("submit_application", "authorize_external_task"):
        assert CATALOG_BY_KEY[key].floor == ActionTier.ask  # can't be set to may


def test_effective_tier_defaults_and_user_can_only_tighten():
    prof = default_authority_profile("u")
    assert effective_tier(prof, "submit_application") == ActionTier.ask      # default
    # tighten ask -> never is allowed
    prof.tiers["submit_application"] = ActionTier.never
    assert effective_tier(prof, "submit_application") == ActionTier.never
    # an invalid (below-floor) override is ignored by resolution, falling back to default
    prof.tiers["submit_application"] = ActionTier.may
    assert effective_tier(prof, "submit_application") == ActionTier.ask


def test_validate_override_rejects_below_floor_and_locked():
    with pytest.raises(ValueError):
        validate_override("submit_application", ActionTier.may)   # below ask floor
    with pytest.raises(ValueError):
        validate_override("enter_credentials", ActionTier.ask)    # locked invariant
    with pytest.raises(ValueError):
        validate_override("no_such_action", ActionTier.ask)
    # tightening is fine
    validate_override("submit_application", ActionTier.never)
    validate_override("contact_recruiter", ActionTier.never)


def test_can_delegate_only_ask_floor_non_locked():
    assert can_delegate("submit_application") is True
    assert can_delegate("enter_credentials") is False   # locked
    assert can_delegate("discover_jobs") is False        # may-floor, needs no authorization


def test_authorize_may_never_and_ask():
    prof = default_authority_profile("u")
    # may -> user_approved
    assert authorize(prof, "discover_jobs").mode == "user_approved"
    # never (an invariant) -> None (refuse)
    assert authorize(prof, "fabricate_skill") is None
    # ask with no rule -> None (live confirm required)
    assert authorize(prof, "submit_application") is None


def test_authorize_ask_with_matching_delegation_rule():
    prof = default_authority_profile("u")
    prof.delegation_rules.append(DelegationRule(
        action_key="submit_application",
        predicate={"role_families": ["infrastructure"], "min_trust": 70, "salary_min": 150000},
    ))
    # matching context -> delegated
    ok = authorize(prof, "submit_application",
                   {"role_family": "infrastructure", "trust": 85, "salary": 160000, "confidence": 0.9})
    assert ok is not None and ok.mode == "delegated" and ok.confidence == 0.9
    # a context that fails the predicate -> None (falls back to a live confirm)
    assert authorize(prof, "submit_application",
                     {"role_family": "sales", "trust": 85, "salary": 160000}) is None
    # a disabled rule never fires
    prof.delegation_rules[0].enabled = False
    assert authorize(prof, "submit_application",
                     {"role_family": "infrastructure", "trust": 85, "salary": 160000}) is None


# ---- A3.3 enforcement: resolve an interpreted intent against the profile ----

def test_intent_action_key_maps_intents_and_playbooks():
    assert intent_action_key("start_playbook", {"playbook": "apply_job"}) == "submit_application"
    assert intent_action_key("start_playbook", {"playbook": "auto_apply"}) == "authorize_external_task"
    assert intent_action_key("start_playbook", {"playbook": "tailor"}) == "tailor_resume"
    assert intent_action_key("research_company", {}) == "research_company"
    assert intent_action_key("get_job_details", {}) == "read_job_source"
    # a read/navigate flow maps to no gated action
    assert intent_action_key("navigate", {"section": "matches"}) is None
    assert intent_action_key("start_playbook", {"playbook": "walk_matches"}) is None


def test_campaign_create_freely_but_gate_turning_on_automation():
    # "create freely, gate automation": creating a campaign / reading a version plan are ungated;
    # turning the campaign's auto-apply ON needs an explicit confirm (authorize_external_task).
    assert intent_action_key("create_campaign", {}) is None
    assert intent_action_key("campaign_version_plan", {}) is None
    assert intent_action_key("campaign_autoapply", {"on": True}) == "authorize_external_task"
    assert intent_action_key("campaign_autoapply", {"on": False}) is None   # turning off is safe
    prof = default_authority_profile("u")
    assert gate(prof, "create_campaign", {}) is None            # just runs
    on = gate(prof, "campaign_autoapply", {"on": True})
    assert on["effective_tier"] == "ask" and on["decision"] == "confirm"
    assert gate(prof, "campaign_autoapply", {"on": False}) is None   # off dispatches directly


def test_gate_runs_may_confirms_ask_refuses_never():
    prof = default_authority_profile("u")
    # may -> run, no prompt
    may = gate(prof, "start_playbook", {"playbook": "tailor"})
    assert may["effective_tier"] == "may" and may["decision"] == "run"
    # ask -> confirm
    ask = gate(prof, "start_playbook", {"playbook": "apply_job"})
    assert ask["action_key"] == "submit_application"
    assert ask["effective_tier"] == "ask" and ask["decision"] == "confirm"
    # a read/navigate intent is ungated (just runs)
    assert gate(prof, "navigate", {"section": "matches"}) is None


def test_gate_never_is_refused_with_reason():
    prof = default_authority_profile("u")
    prof.tiers["submit_application"] = ActionTier.never   # user turned it off
    out = gate(prof, "start_playbook", {"playbook": "apply_job"})
    assert out["decision"] == "refuse" and "never" in out["reason"]


def test_gate_floor_holds_even_if_user_set_may():
    # A system-floored action can't be loosened to may — effective_tier ignores the bad
    # override, so gate still asks.
    prof = default_authority_profile("u")
    prof.tiers["submit_application"] = ActionTier.may     # below ask floor -> invalid
    out = gate(prof, "start_playbook", {"playbook": "apply_job"})
    assert out["effective_tier"] == "ask" and out["decision"] == "confirm"


def test_gate_delegation_rule_authorizes_an_ask_action():
    prof = default_authority_profile("u")
    prof.delegation_rules.append(DelegationRule(
        action_key="submit_application", predicate={"role_families": ["infrastructure"], "min_trust": 70}))
    out = gate(prof, "start_playbook", {"playbook": "apply_job"},
               {"role_family": "infrastructure", "trust": 85})
    assert out["decision"] == "run" and out["mode"] == "delegated" and out["rule_id"]
    # a context the rule doesn't cover still asks
    out2 = gate(prof, "start_playbook", {"playbook": "apply_job"}, {"role_family": "sales", "trust": 85})
    assert out2["decision"] == "confirm"


def test_profile_round_trips_through_sql(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'auth.sqlite').as_posix()}")
    create_schema(engine)
    repo: SqlRepository[AuthorityProfile] = SqlRepository(engine, SPECS["authority_profiles"])
    prof = default_authority_profile("u7")
    prof.tiers["contact_recruiter"] = ActionTier.never
    prof.delegation_rules.append(DelegationRule(action_key="submit_application",
                                                predicate={"min_trust": 60}))
    repo.add(prof)

    got = repo.get("u7")
    assert got is not None
    assert got.tiers["contact_recruiter"] == ActionTier.never
    assert got.delegation_rules[0].action_key == "submit_application"
    assert got.delegation_rules[0].predicate == {"min_trust": 60}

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

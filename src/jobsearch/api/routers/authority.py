"""Authority Profile API (A3.2) — read the catalog + the user's rules, move a tier, and
add/remove bounded delegation rules.

The server is the guard: it rejects moving a safety-critical action below its floor, changing
a locked invariant, or attaching a delegation rule to anything that isn't an ask-floor action.
A user can always make a rule MORE restrictive; they can never loosen what the system forbids.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    ActionStateOut,
    AuthorityOut,
    DelegationCreate,
    TierUpdate,
)
from jobsearch.engines.authority import (
    ACTION_CATALOG,
    CATALOG_BY_KEY,
    can_delegate,
    default_authority_profile,
    effective_tier,
    validate_override,
)
from jobsearch.models import AuthorityProfile, DelegationRule

router = APIRouter(prefix="/api/v1/authority", tags=["authority"])


def _profile(state: StateDep, user_id: str) -> AuthorityProfile:
    return state.authority.get(user_id) or default_authority_profile(user_id)


def _view(profile: AuthorityProfile) -> AuthorityOut:
    actions = [
        ActionStateOut(
            key=a.key, label=a.label, group=a.group, default=a.default, floor=a.floor,
            locked=a.locked, enforced_by=a.enforced_by,
            effective=effective_tier(profile, a.key), can_delegate=can_delegate(a.key),
        )
        for a in ACTION_CATALOG
    ]
    return AuthorityOut(actions=actions, delegations=list(profile.delegation_rules))


@router.get("", response_model=AuthorityOut)
def get_authority(user: CurrentUser, state: StateDep) -> AuthorityOut:
    """The catalog with the user's effective tiers + their delegation rules."""
    return _view(_profile(state, user.id))


@router.put("/{key}", response_model=AuthorityOut)
def set_tier(key: str, body: TierUpdate, user: CurrentUser, state: StateDep) -> AuthorityOut:
    """Move an action's tier. 400 below its floor or if it's a locked invariant."""
    try:
        validate_override(key, body.tier)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    profile = _profile(state, user.id)
    profile.tiers[key] = body.tier
    state.authority.add(profile)
    return _view(profile)


@router.post("/delegations", response_model=AuthorityOut, status_code=status.HTTP_201_CREATED)
def add_delegation(body: DelegationCreate, user: CurrentUser, state: StateDep) -> AuthorityOut:
    """Add a bounded standing pre-authorization for an ask-floor action."""
    if body.action_key not in CATALOG_BY_KEY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unknown action '{body.action_key}'")
    if not can_delegate(body.action_key):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{body.action_key} can't be delegated (only an ask-tier, non-locked action can)",
        )
    profile = _profile(state, user.id)
    profile.delegation_rules.append(DelegationRule(
        action_key=body.action_key, predicate=body.predicate, enabled=body.enabled))
    state.authority.add(profile)
    return _view(profile)


@router.delete("/delegations/{rule_id}", response_model=AuthorityOut)
def remove_delegation(rule_id: str, user: CurrentUser, state: StateDep) -> AuthorityOut:
    profile = _profile(state, user.id)
    kept = [r for r in profile.delegation_rules if r.id != rule_id]
    if len(kept) == len(profile.delegation_rules):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "delegation rule not found")
    profile.delegation_rules = kept
    state.authority.add(profile)
    return _view(profile)

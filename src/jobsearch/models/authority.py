"""The Authority Profile (A3) — the user's editable may / ask / never rules for the agent.

Two layers, deliberately separate:

* **Tiers** govern the agent's *discretionary* actions (submit, contact, schedule). A user
  can make any action MORE restrictive, never less — each action has a ``floor`` it can't go
  below — so there is no "set submit to may": blanket auto-submit is impossible by
  construction. Delegation is expressed ONLY through bounded :class:`DelegationRule`\\s.
* **Invariants** (no fabrication, no blocked employer, no duplicate, no credentials) are
  ``never`` + ``locked`` here for transparency, but their real teeth are in the pipeline
  (the evidence guard, the blocklist, the dedup check) — a tier a user can't see is not a
  safety guarantee, so the lock is a mirror of code enforcement, not a substitute for it.
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id


class ActionTier(str, Enum):
    may = "may"      # least restrictive — run without a prompt
    ask = "ask"      # confirm with the user first
    never = "never"  # refuse + explain


#: Tier ordering: a user may only move an action toward MORE restrictive (a higher value).
TIER_ORDER = {"may": 0, "ask": 1, "never": 2}


class ActionDef(DomainModel):
    """One agent action in the catalog: its default tier, the floor it can't go below, and
    whether it's a locked invariant. ``enforced_by`` names where the real enforcement lives
    (so the catalog documents, rather than impersonates, the pipeline's guarantees)."""

    key: str
    label: str
    group: str                       # discover | analyze | prepare | edit | account | contact | submit | invariant
    default: ActionTier
    floor: ActionTier
    locked: bool = False             # floor==never AND not user-settable
    enforced_by: str = ""            # evidence_guard | blocklist | dedup | constraint | system


class DelegationRule(DomainModel):
    """A bounded standing pre-authorization for an ask-tier action — the ONLY way to let the
    agent act without a live prompt. Scoped by a predicate (role families, min confidence/
    trust, salary floor, locations, employer allowlist) so it can never be a blanket grant."""

    id: str = Field(default_factory=lambda: new_id("dgr_"))
    action_key: str                  # an ask-floor, non-locked action
    predicate: dict = Field(default_factory=dict)
    enabled: bool = True


class AuthorityProfile(DomainModel):
    """The user's per-user overrides (within floors) + their delegation rules. Absent an
    override, an action resolves to its catalog default — so a brand-new user is governed by
    the seeded defaults with an empty profile."""

    user_id: str
    tiers: dict[str, ActionTier] = Field(default_factory=dict)
    delegation_rules: list[DelegationRule] = Field(default_factory=list)


class AuthorizationDecision(DomainModel):
    """The outcome of resolving an action against a profile: run it (``user_approved`` /
    ``delegated``), or ``None`` from :func:`authorize` meaning "ask the user / refuse".
    Mirrors the fields the B2 receipt records for a submission."""

    mode: str                        # "user_approved" | "delegated"
    rule_id: str = ""
    confidence: Optional[float] = None
    consent_scopes: list[str] = Field(default_factory=list)

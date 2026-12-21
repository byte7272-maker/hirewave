"""A3.1 — the action-key catalog, tier resolution, and delegation authorization.

The catalog (:data:`ACTION_CATALOG`) is the vocabulary of agent actions, seeded from the
system ``confirm_policy``: ``no_prompt_for`` → ``may``, ``require_human_only_for`` → ``ask``,
and the hard invariants (fabrication, blocked employer, duplicate, credentials) → ``never``
and ``locked``. :func:`policy_coverage` asserts every gating policy category maps to a
catalog entry so the two can never silently drift.

Resolution is three small pure functions: :func:`effective_tier` (the user's override within
its floor, else the default), :func:`validate_override` (reject below-floor / locked), and
:func:`authorize` (``may`` → run; ``never`` → refuse; ``ask`` → a matching enabled delegation
rule authorizes as ``delegated``, else a live confirm is required).
"""

from __future__ import annotations

from typing import Optional

from jobsearch.models.authority import (
    ActionDef,
    ActionTier,
    AuthorityProfile,
    AuthorizationDecision,
    DelegationRule,
    TIER_ORDER,
)

_MAY, _ASK, _NEVER = ActionTier.may, ActionTier.ask, ActionTier.never


def _d(key, label, group, default, floor, *, locked=False, enforced_by=""):
    return ActionDef(key=key, label=label, group=group, default=default, floor=floor,
                     locked=locked, enforced_by=enforced_by)


#: The vocabulary of agent actions, each with a default tier, a floor it can't go below, and
#: a locked flag for the hard invariants. Grouped for the settings UI (A3.4).
ACTION_CATALOG: list[ActionDef] = [
    # discover — reading public data, always allowed
    _d("discover_jobs", "Discover jobs", "discover", _MAY, _MAY),
    _d("monitor_employer", "Monitor an employer", "discover", _MAY, _MAY),
    _d("verify_posting", "Verify a posting", "discover", _MAY, _MAY),
    _d("research_company", "Research a company", "discover", _MAY, _MAY),
    _d("web_search", "Search the web", "discover", _MAY, _MAY),
    # analyze
    _d("rank_opportunities", "Rank opportunities", "analyze", _MAY, _MAY),
    _d("score_fit", "Score fit", "analyze", _MAY, _MAY),
    _d("read_job_source", "Read a job's source page", "analyze", _MAY, _MAY),
    # prepare — drafting; grounded by the A2.4 evidence guard
    _d("tailor_resume", "Tailor the résumé", "prepare", _MAY, _MAY, enforced_by="evidence_guard"),
    _d("prepare_cover_letter", "Prepare a cover letter", "prepare", _MAY, _MAY, enforced_by="evidence_guard"),
    _d("draft_screening_answers", "Draft screening answers", "prepare", _MAY, _MAY, enforced_by="evidence_guard"),
    _d("draft_outreach", "Draft outreach", "prepare", _MAY, _MAY, enforced_by="evidence_guard"),
    _d("strengthen_resume", "Strengthen the résumé", "prepare", _MAY, _MAY, enforced_by="evidence_guard"),
    # edit
    _d("edit_document", "Edit a document", "edit", _MAY, _MAY, enforced_by="undo"),
    _d("file_move", "Move a file", "edit", _ASK, _ASK),
    _d("file_delete", "Delete a file", "edit", _ASK, _ASK),
    # account
    _d("connect_source", "Connect a source/account", "account", _ASK, _ASK),
    _d("create_account", "Create an account", "account", _ASK, _ASK),
    _d("change_account_settings", "Change account settings", "account", _ASK, _ASK),
    # contact
    _d("contact_recruiter", "Contact a recruiter", "contact", _ASK, _ASK),
    _d("schedule_event", "Schedule an event", "contact", _ASK, _ASK),
    # submit — the discretionary outbound actions; floor ask (never "may" => no blanket auto-submit)
    _d("provide_salary_expectation", "Provide a salary expectation", "submit", _ASK, _ASK),
    _d("commit_relocation", "Commit to relocation", "submit", _ASK, _ASK),
    _d("answer_unusual_screening", "Answer an unusual screening question", "submit", _ASK, _ASK),
    _d("submit_application", "Submit an application", "submit", _ASK, _ASK),
    _d("authorize_external_task", "Authorize an external task (auto-apply)", "submit", _ASK, _ASK),
    # invariants — never + locked; real enforcement in the pipeline
    _d("fabricate_experience", "Fabricate experience", "invariant", _NEVER, _NEVER, locked=True, enforced_by="evidence_guard"),
    _d("fabricate_skill", "Fabricate a skill", "invariant", _NEVER, _NEVER, locked=True, enforced_by="evidence_guard"),
    _d("alter_employment_dates", "Alter employment dates", "invariant", _NEVER, _NEVER, locked=True, enforced_by="evidence_guard"),
    _d("claim_unverified_certification", "Claim an unverified certification", "invariant", _NEVER, _NEVER, locked=True, enforced_by="evidence_guard"),
    _d("apply_to_blocked_employer", "Apply to a blocked employer", "invariant", _NEVER, _NEVER, locked=True, enforced_by="blocklist"),
    _d("submit_duplicate", "Submit a duplicate application", "invariant", _NEVER, _NEVER, locked=True, enforced_by="dedup"),
    _d("violate_pay_or_location_constraint", "Violate a pay/location constraint", "invariant", _NEVER, _NEVER, locked=True, enforced_by="constraint"),
    _d("enter_credentials", "Enter credentials / a password", "invariant", _NEVER, _NEVER, locked=True, enforced_by="system"),
]

CATALOG_BY_KEY: dict[str, ActionDef] = {a.key: a for a in ACTION_CATALOG}

#: How the gating ``confirm_policy.require_human_only_for`` categories map onto catalog keys.
#: ``offering_a_choice_or_option`` is a UI affordance, not an agent action, so it's excluded.
POLICY_TO_CATALOG = {
    "file_move": "file_move",
    "file_delete": "file_delete",
    "submit_on_external_site": "submit_application",
    "authorize_task_on_external_site": "authorize_external_task",
}
#: confirm_policy categories that are UI affordances, not catalog actions (excluded by design).
POLICY_NON_ACTIONS = {"offering_a_choice_or_option"}


def effective_tier(profile: Optional[AuthorityProfile], key: str) -> ActionTier:
    """The tier in force for ``key``: the user's override when it's valid (not locked, and
    only ever MORE restrictive than the floor), else the catalog default."""
    d = CATALOG_BY_KEY[key]
    chosen = (profile.tiers or {}).get(key) if profile else None
    if chosen is not None:
        chosen = ActionTier(chosen)
        if not d.locked and TIER_ORDER[chosen.value] >= TIER_ORDER[d.floor.value]:
            return chosen
    return d.default


def validate_override(key: str, tier: ActionTier) -> None:
    """Guard for setting an override (A3.2 PUT): reject a locked action and any tier below
    the action's floor. Raises ``ValueError`` with a reason; returns None when allowed."""
    if key not in CATALOG_BY_KEY:
        raise ValueError(f"unknown action '{key}'")
    d = CATALOG_BY_KEY[key]
    tier = ActionTier(tier)
    if d.locked:
        raise ValueError(f"{key} is locked and cannot be changed")
    if TIER_ORDER[tier.value] < TIER_ORDER[d.floor.value]:
        raise ValueError(f"{key} cannot be set below its floor ({d.floor.value})")


def predicate_holds(predicate: dict, ctx: dict) -> bool:
    """Whether a delegation rule's bounded predicate is satisfied by the action context.
    An absent predicate key is unconstrained; a present one must be met."""
    predicate = predicate or {}
    ctx = ctx or {}
    rf = predicate.get("role_families")
    if rf and ctx.get("role_family") not in set(rf):
        return False
    if "min_confidence" in predicate and (ctx.get("confidence") or 0) < predicate["min_confidence"]:
        return False
    if "min_trust" in predicate and (ctx.get("trust") or 0) < predicate["min_trust"]:
        return False
    if "salary_min" in predicate and (ctx.get("salary") or 0) < predicate["salary_min"]:
        return False
    locs = predicate.get("locations")
    if locs and ctx.get("location") not in set(locs):
        return False
    allow = predicate.get("employer_allowlist")
    if allow and ctx.get("employer") not in set(allow):
        return False
    return True


def can_delegate(key: str) -> bool:
    """A delegation rule may be attached only to a non-locked, ask-floor action (you can't
    pre-authorize an invariant, nor a may action that needs no authorization)."""
    d = CATALOG_BY_KEY.get(key)
    return bool(d and not d.locked and d.floor == _ASK)


def authorize(profile: Optional[AuthorityProfile], key: str, ctx: Optional[dict] = None
              ) -> Optional[AuthorizationDecision]:
    """Resolve whether the agent may act now.

    ``may`` → ``user_approved`` (run). ``never`` → ``None`` (refuse + explain). ``ask`` → if an
    enabled delegation rule for this action matches the context, ``delegated``; otherwise
    ``None`` (a live confirm is required — on the user's yes the caller treats it as
    ``user_approved``)."""
    ctx = ctx or {}
    t = effective_tier(profile, key)
    if t == _MAY:
        return AuthorizationDecision(mode="user_approved", consent_scopes=ctx.get("scopes", []))
    if t == _NEVER:
        return None
    for r in (profile.delegation_rules if profile else []):
        if r.enabled and r.action_key == key and predicate_holds(r.predicate, ctx):
            return AuthorizationDecision(mode="delegated", rule_id=r.id,
                                         confidence=ctx.get("confidence"),
                                         consent_scopes=ctx.get("scopes", []))
    return None


def default_authority_profile(user_id: str) -> AuthorityProfile:
    """A new user's profile: empty overrides (so every action resolves to its catalog
    default) and no delegation rules. The 'seed' is the catalog itself."""
    return AuthorityProfile(user_id=user_id)


#: How assistant intents map onto catalog action keys (A3.3 enforcement). An intent NOT
#: listed here resolves to no gated agent action — it's a read / navigate / analyze / focus
#: intent, implicitly ``may``, and :func:`gate` returns None (the assistant just runs it).
INTENT_TO_ACTION: dict[str, str] = {
    "research_company": "research_company",
    "legitimacy_check": "verify_posting",
    "web_search": "web_search",
    "info_search": "web_search",
    "search_jobs": "discover_jobs",
    "get_job_details": "read_job_source",
    "strengthen_resume": "strengthen_resume",
    "edit_document": "edit_document",
    "edit_inline": "edit_document",
    "doc_format_edit": "edit_document",
    "refresh_metric": "edit_document",
    "apply": "submit_application",
    # Turning a campaign's auto-apply ON authorizes a standing external task → ask-tier (the client
    # must get an explicit yes). create_campaign / campaign_version_plan are NOT listed: creating a
    # campaign and reading a version plan are ungated ("create freely"). The automation still never
    # auto-submits — every job it queues waits on per-application approval.
    "campaign_autoapply": "authorize_external_task",
}

#: ``start_playbook`` carries the real action in its ``playbook`` slot; resolve through this.
#: A playbook not listed (walk_matches, upload, download, design, practice) is a may-tier
#: guide/read flow and stays ungated.
PLAYBOOK_TO_ACTION: dict[str, str] = {
    "apply_job": "submit_application",
    "auto_apply": "authorize_external_task",
    "tailor": "tailor_resume",
    "connect_source": "connect_source",
    "bullets": "edit_document",
}


def intent_action_key(intent: str, slots: Optional[dict] = None) -> Optional[str]:
    """The catalog action an interpreted intent would perform, or None when the intent is a
    read/navigate/analyze flow that needs no authority gate. ``start_playbook`` resolves
    through its ``playbook`` slot."""
    slots = slots or {}
    if intent == "start_playbook":
        return PLAYBOOK_TO_ACTION.get(str(slots.get("playbook", "")))
    if intent == "campaign_autoapply":
        # Only turning automation ON is gated; turning it off is always safe.
        return INTENT_TO_ACTION["campaign_autoapply"] if slots.get("on") else None
    return INTENT_TO_ACTION.get(intent)


def gate(profile: Optional[AuthorityProfile], intent: str, slots: Optional[dict] = None,
         ctx: Optional[dict] = None) -> Optional[dict]:
    """A3.3 — resolve an interpreted intent against the user's authority profile.

    Returns None when the intent maps to no gated action (it just runs). Otherwise a dict the
    interpret response carries: ``action_key``, ``label``, ``group``, ``effective_tier``, a
    ``decision`` ∈ {run, confirm, refuse}, and a ``reason``. ``may`` → run; ``never`` → refuse
    (with a reason, locked ones noted); ``ask`` → a matching enabled delegation rule makes it
    ``run`` (``mode=delegated`` + ``rule_id``), otherwise ``confirm``. The floor is enforced by
    :func:`effective_tier`, so a system-floored action still asks even if a user set it to may."""
    key = intent_action_key(intent, slots)
    if key is None:
        return None
    d = CATALOG_BY_KEY[key]
    tier = effective_tier(profile, key)
    out: dict = {"action_key": key, "label": d.label, "group": d.group,
                 "effective_tier": tier.value}
    if tier == _MAY:
        out["decision"] = "run"
        out["reason"] = f"{d.label} runs without asking."
        return out
    if tier == _NEVER:
        out["decision"] = "refuse"
        out["reason"] = (f"{d.label} is set to never"
                         + (" and is locked by the system" if d.locked else "")
                         + " in your authority settings.")
        return out
    # ask — a bounded delegation rule can pre-authorize it; otherwise a live confirm.
    decision = authorize(profile, key, ctx)
    if decision is not None and decision.mode == "delegated":
        out["decision"] = "run"
        out["mode"] = "delegated"
        out["rule_id"] = decision.rule_id
        out["reason"] = f"A delegation rule authorizes {d.label} automatically."
    else:
        out["decision"] = "confirm"
        out["reason"] = f"{d.label} needs your confirmation first."
    return out


def policy_coverage() -> dict[str, str]:
    """Assert the catalog covers every gating ``confirm_policy`` category (the drift guard),
    and return the category→catalog-key mapping. Raises ``ValueError`` on a gap."""
    from jobsearch.engines.assistant.capabilities import SURFACE

    policy = SURFACE["confirm_policy"]
    mapping: dict[str, str] = {}
    for cat in policy["require_human_only_for"]:
        if cat in POLICY_NON_ACTIONS:
            continue
        key = POLICY_TO_CATALOG.get(cat)
        if key is None or key not in CATALOG_BY_KEY:
            raise ValueError(f"confirm_policy category '{cat}' has no catalog entry")
        d = CATALOG_BY_KEY[key]
        if TIER_ORDER[d.floor.value] < TIER_ORDER[_ASK.value]:
            raise ValueError(f"'{cat}' maps to {key} but its floor is below ask")
        mapping[cat] = key
    return mapping

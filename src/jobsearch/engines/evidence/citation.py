"""A2.4 core — evidence-citation threading (the deterministic, authoritative pass).

The LLM transforms presentation, but it never decides whether a line is grounded: a
deterministic server-side pass does. This module holds that pass and the retrieval that
feeds it. It is pure and offline (token overlap + regex), so the trust guarantees are
testable without a model and can never be talked out of by a prompt.

* :func:`retrieve_evidence` ranks the user's vault for a job (verified + quantified first).
* :func:`verify_line` tags one generated line ``sourced`` / ``needs_check`` / ``proposed``.
* :func:`accept_line` is the attestation path: the user approves a line → it mints a
  ``user_attested`` item and the line comes back ``sourced``. Approval IS the verification.

The guard here protects against the *AI* inventing a fact; it never blocks the *user* from
stating their own. The one hard wall (a delegated auto-submit may use only ``sourced``
claims) lives at the submission path — this module just makes the status it keys on honest.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

from jobsearch.engines.assistant.intent import _token_overlap
from jobsearch.engines.evidence.engine import _FIGURE_RE
from jobsearch.models import AttributedLine, EvidenceItem, EvidenceKind, Figure

#: A line must share at least this token overlap with a cited item to count as drawn from
#: it (rather than the model having attached an unrelated citation).
_RELATED_MIN = 0.25


def _norm_fig(s: str) -> str:
    """Normalize a figure for comparison: drop spaces, lowercase, trim trailing dots."""
    return re.sub(r"\s+", "", (s or "")).lower().rstrip(".")


def line_figures(text: str) -> list[str]:
    """Every quantified figure in a line (same grammar the extractor uses)."""
    return [m.group(0).strip() for m in _FIGURE_RE.finditer(text or "")]


def retrieve_evidence(
    items: Iterable[EvidenceItem], job, *, k: int = 24
) -> list[EvidenceItem]:
    """Rank the vault for a job so generation draws from the most relevant facts first.
    Verified and quantified items win ties — the strongest evidence leads. Deterministic
    (token overlap); an embedder can refine this later without changing the contract."""
    jtext = job.to_matching_text() if hasattr(job, "to_matching_text") else \
        f"{getattr(job, 'title', '')} {getattr(job, 'description', '')}"
    scored: list[tuple[EvidenceItem, float]] = []
    for it in items:
        blob = " ".join(x for x in (it.text, it.skill_name, it.company, it.title,
                                    it.credential) if x)
        scored.append((it, _token_overlap(blob, jtext)))
    scored.sort(key=lambda t: (t[0].verified, bool(t[0].figures), t[1]), reverse=True)
    return [it for it, _ in scored[:k]]


def verify_line(line_text: str, cite_ids: Iterable, by_id: dict) -> AttributedLine:
    """The authoritative pass over one generated line.

    ``cite_ids`` are whatever keys the generator emitted (fact numbers or evidence ids);
    ``by_id`` maps those keys to :class:`EvidenceItem`. Keys not in ``by_id`` are dropped
    (the model citing an id that doesn't exist cannot launder a claim)."""
    cited = [by_id[i] for i in cite_ids if i in by_id]
    out = AttributedLine(text=line_text, evidence_ids=[c.id for c in cited])

    # (a) Figure check — a transparency nudge, never a wall. Any number the line states that
    #     no cited item backs (in its structured figures OR its own text) is surfaced for the
    #     user to confirm. Crediting the cited text too avoids false nudges on a user-attested
    #     item whose numbers live in prose rather than parsed Figure objects.
    figs = line_figures(line_text)
    allowed = {_norm_fig(f.value) for c in cited for f in c.figures}
    allowed |= {_norm_fig(x) for c in cited for x in line_figures(c.text)}
    out.figures_used = figs
    out.unsourced_figures = [f for f in figs if _norm_fig(f) not in allowed]

    # (b) Relatedness — the line must actually draw on a cited item.
    related = any(_token_overlap(line_text, c.text) >= _RELATED_MIN for c in cited)

    if cited and related and all(c.verified for c in cited):
        out.status = "sourced"
    elif cited and related:
        out.status = "needs_check"
        out.note = "drawn from unverified evidence"
    else:
        out.status = "proposed"
        out.note = "AI draft — accept, edit, or discard"

    if out.unsourced_figures and out.status != "proposed":
        out.note = f"confirm figure {out.unsourced_figures[0]}?"
    return out


def _item_blob(it: EvidenceItem) -> str:
    return " ".join(x for x in (it.text, it.skill_name, it.company, it.title, it.credential) if x)


def split_sentences(text: str) -> list[str]:
    """Split a paragraph into sentence-ish lines for per-line attribution."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if s.strip()]


def attribute_lines(
    lines: Iterable[str], candidates: Iterable[EvidenceItem], *, k: int = 3
) -> list[AttributedLine]:
    """Post-hoc attribution: for each generated line, cite the vault items it most overlaps
    with, then run :func:`verify_line`. The server decides grounding from the content — it
    never trusts the model to self-cite — so every line gets an honest status even for a
    deterministic (no-LLM) generation."""
    cands = list(candidates)
    out: list[AttributedLine] = []
    for text in lines:
        ranked = sorted(cands, key=lambda it: _token_overlap(text, _item_blob(it)), reverse=True)
        chosen = [it for it in ranked if _token_overlap(text, _item_blob(it)) >= _RELATED_MIN][:k]
        by_id = {it.id: it for it in chosen}
        out.append(verify_line(text, list(by_id.keys()), by_id))
    return out


def unsourced_claims(claims: Iterable[AttributedLine]) -> list[AttributedLine]:
    """Claims that are NOT ``sourced`` (i.e. ``proposed`` or ``needs_check``) — the ones a
    delegated, unattended submission must never send."""
    return [c for c in claims if c.status != "sourced"]


def all_sourced(claims: Iterable[AttributedLine]) -> bool:
    """True when every claim is ``sourced`` — the precondition for a delegated auto-submit."""
    return not unsourced_claims(claims)


def accept_line(
    engine, user_id: str, line: AttributedLine, *,
    kind: EvidenceKind = EvidenceKind.accomplishment,
) -> tuple[EvidenceItem, AttributedLine]:
    """The attestation path: the user approves ``line`` (or states its fact). Mints a
    verified ``user_attested`` item from the line's text + figures and re-runs the line,
    which now comes back ``sourced``. No lecture, no dead-end — approval is verification."""
    figures = [Figure(value=f, raw=f) for f in (line.figures_used or line_figures(line.text))]
    item = engine.attest(user_id, line.text, kind=kind, figures=figures)
    verified = verify_line(line.text, [item.id], {item.id: item})
    return item, verified

"""A2.4 core — the deterministic citation pass (verify_line), retrieval, and attestation.

These are the never-regress trust guarantees: a line is only ``sourced`` when it cites a
verified item it actually draws on; an AI-introduced number with no source is flagged (not
hard-blocked); a cited id that doesn't exist is dropped; and the user approving a line mints
a verified item so the line becomes ``sourced``.
"""

from __future__ import annotations

from jobsearch.engines.evidence import (
    EvidenceEngine,
    accept_line,
    all_sourced,
    attribute_lines,
    retrieve_evidence,
    unsourced_claims,
    verify_line,
)
from jobsearch.models import AttributedLine, EvidenceItem, EvidenceKind, Figure, JobPosting
from jobsearch.store import InMemoryRepository


def _item(text, *, verified=False, figures=None, kind=EvidenceKind.accomplishment):
    it = EvidenceItem(user_id="u", kind=kind, text=text,
                      figures=figures or []).with_fingerprint()
    if verified:
        it.mark_verified()
    return it


def test_sourced_when_verified_and_related():
    ev = _item("Reduced infrastructure costs 27% at Globex", verified=True,
               figures=[Figure(value="27%", unit="percent")])
    line = verify_line("Cut infrastructure costs 27% across the org", [1], {1: ev})
    assert line.status == "sourced"
    assert line.evidence_ids == [ev.id] and not line.unsourced_figures


def test_needs_check_when_cited_item_is_unverified():
    ev = _item("Led a platform team of 12 engineers", verified=False)
    line = verify_line("Led a platform team of 12 engineers", [1], {1: ev})
    assert line.status == "needs_check" and "unverified" in line.note


def test_proposed_when_no_cite_or_unrelated():
    # no citation at all
    bare = verify_line("Visionary leader who drives synergy", [], {})
    assert bare.status == "proposed" and "accept" in bare.note.lower()
    # a citation that the line doesn't actually draw on (no token overlap)
    ev = _item("Managed vendor contracts and budgets", verified=True)
    unrelated = verify_line("Fluent in conversational Japanese", [1], {1: ev})
    assert unrelated.status == "proposed"


def test_invented_citation_id_is_dropped():
    ev = _item("Shipped the billing service", verified=True)
    line = verify_line("Shipped the billing service", [1, 99], {1: ev})
    assert line.evidence_ids == [ev.id]  # the id 99 that doesn't exist is dropped


def test_ai_introduced_figure_is_flagged_not_blocked():
    # The cited item has NO figure; the line states "40%". It must still be usable
    # (sourced, since the item is verified + related) but the unsourced number is surfaced.
    ev = _item("Improved incident response time", verified=True)
    line = verify_line("Improved incident response time 40%", [1], {1: ev})
    assert line.status == "sourced"                 # not hard-blocked
    assert "40%" in line.unsourced_figures          # but flagged
    assert "confirm figure 40%" in line.note


def test_accept_line_mints_user_attested_and_becomes_sourced():
    eng = EvidenceEngine(repo=InMemoryRepository())
    draft = AttributedLine(text="Hold an AWS Solutions Architect certification", status="proposed")
    item, verified = accept_line(eng, "u", draft, kind=EvidenceKind.certification)
    assert item.verified is True and item.source.value == "user_attested"
    assert verified.status == "sourced" and verified.evidence_ids == [item.id]
    # the attested item is now in the vault
    assert eng.evidence.get(item.id) is not None


def test_retrieve_ranks_verified_and_quantified_first():
    unver = _item("Generic teamwork statement", verified=False)
    ver_plain = _item("Managed Kubernetes clusters in production", verified=True)
    ver_fig = _item("Cut cloud spend 30% on Kubernetes", verified=True,
                    figures=[Figure(value="30%", unit="percent")])
    job = JobPosting(title="Platform Engineer", company="Globex",
                     description="Kubernetes production cloud cost optimization",
                     requirements=["Kubernetes"])
    ranked = retrieve_evidence([unver, ver_plain, ver_fig], job, k=3)
    # both verified ahead of the unverified; the quantified verified one leads
    assert ranked[0] is ver_fig
    assert ranked.index(ver_plain) < ranked.index(unver)


def test_attribute_lines_tags_each_line_by_its_best_match():
    verified = _item("Reduced infrastructure costs 27% at Globex", verified=True,
                     figures=[Figure(value="27%", unit="percent")])
    unverified = _item("Mentored five junior engineers", verified=False)
    lines = [
        "You reduced infrastructure costs 27% in your last role",   # -> sourced (verified)
        "You mentored junior engineers on the team",                 # -> needs_check (unverified)
        "You are a visionary thought leader",                        # -> proposed (no match)
    ]
    out = attribute_lines(lines, [verified, unverified])
    assert out[0].status == "sourced" and out[0].evidence_ids == [verified.id]
    assert out[1].status == "needs_check"
    assert out[2].status == "proposed"


def test_sourced_predicates():
    srcd = verify_line("x", [], {})      # proposed
    s = _item("Shipped the billing service", verified=True)
    good = verify_line("Shipped the billing service", [1], {1: s})  # sourced
    assert good.status == "sourced" and srcd.status == "proposed"
    assert all_sourced([good]) is True
    assert all_sourced([good, srcd]) is False
    assert unsourced_claims([good, srcd]) == [srcd]

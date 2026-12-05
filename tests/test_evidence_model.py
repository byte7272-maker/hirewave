"""A2.1 — the EvidenceItem model, its fingerprint, and the repo round-trip.

The vault's trustworthiness rests on two guarantees proved here: same-identity items
collide on one fingerprint (so re-extraction upserts instead of duplicating), and the
nested Figure/OriginRef survive a real SQLite round-trip (so a restart keeps the facts).
"""

from __future__ import annotations

from jobsearch.models import (
    EvidenceItem,
    EvidenceKind,
    EvidenceSource,
    Figure,
    OriginRef,
    evidence_fingerprint,
)
from jobsearch.persistence import SqlRepository, build_engine, create_schema
from jobsearch.persistence.tables import SPECS


def _repo(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'ev.sqlite').as_posix()}")
    create_schema(engine)
    return SqlRepository(engine, SPECS["evidence_items"])


def test_fingerprint_is_identity_based_not_prose():
    # Two employment items for the same role (reworded header text) share a fingerprint —
    # a light reword must NOT read as a new fact.
    a = EvidenceItem(user_id="u", kind=EvidenceKind.employment, company="Acme",
                     title="Staff Engineer", text="Staff Engineer at Acme (2019–2023)").with_fingerprint()
    b = EvidenceItem(user_id="u", kind=EvidenceKind.employment, company="  acme ",
                     title="Staff  Engineer", text="Led the platform team").with_fingerprint()
    assert a.fingerprint == b.fingerprint
    # A different role is a different fingerprint.
    c = EvidenceItem(user_id="u", kind=EvidenceKind.employment, company="Acme",
                     title="Principal Engineer").with_fingerprint()
    assert c.fingerprint != a.fingerprint


def test_fingerprint_uses_the_right_identity_fields_per_kind():
    skill = EvidenceItem(user_id="u", kind=EvidenceKind.skill, skill_name="Kubernetes")
    cert = EvidenceItem(user_id="u", kind=EvidenceKind.certification, credential="AWS SA", issuer="Amazon")
    assert skill.compute_fingerprint() == evidence_fingerprint(EvidenceKind.skill, "Kubernetes")
    assert cert.compute_fingerprint() == evidence_fingerprint(EvidenceKind.certification, "AWS SA", "Amazon")


def test_accomplishment_identity_is_number_insensitive():
    # The SAME claim with a changed number shares a fingerprint (so a figure edit re-confirms
    # the same item), but a different claim does not.
    a = EvidenceItem(user_id="u", kind=EvidenceKind.accomplishment, text="Cut costs 27%").with_fingerprint()
    b = EvidenceItem(user_id="u", kind=EvidenceKind.accomplishment, text="Cut costs 31%").with_fingerprint()
    c = EvidenceItem(user_id="u", kind=EvidenceKind.accomplishment, text="Grew revenue 12%").with_fingerprint()
    assert a.fingerprint == b.fingerprint
    assert a.fingerprint != c.fingerprint


def test_items_default_unverified_and_mark_verified_stamps_time():
    it = EvidenceItem(user_id="u", kind=EvidenceKind.skill, skill_name="Python")
    assert it.verified is False and it.verified_at is None
    it.mark_verified()
    assert it.verified is True and it.verified_by == "user" and it.verified_at


def test_crud_and_find_by_indexed_fields(tmp_path):
    repo = _repo(tmp_path)
    it = EvidenceItem(
        user_id="u1", kind=EvidenceKind.accomplishment, source=EvidenceSource.resume,
        text="Reduced response time 40%",
        figures=[Figure(value="40%", unit="percent", label="response-time improvement", raw="40%")],
        origin_ref=OriginRef(doc_type="resume", doc_id="r1", version=2, section="experience", anchor="exp-1-b2"),
    ).with_fingerprint()
    repo.add(it)

    # find by each promoted column
    assert repo.find(user_id="u1")[0].id == it.id
    assert repo.find(kind=EvidenceKind.accomplishment)[0].id == it.id
    assert repo.find(verified=False)[0].id == it.id
    assert repo.find(fingerprint=it.fingerprint)[0].id == it.id
    assert repo.find(verified=True) == []


def test_nested_figure_and_origin_survive_sql_roundtrip(tmp_path):
    repo = _repo(tmp_path)
    it = EvidenceItem(
        user_id="u2", kind=EvidenceKind.accomplishment,
        text="Reduced costs 27% and shipped 3x faster",
        figures=[
            Figure(value="27%", unit="percent", label="cost reduction", raw="27%"),
            Figure(value="3x", unit="count", label="delivery speed", raw="3x"),
        ],
        origin_ref=OriginRef(section="experience", anchor="exp-2-b3", version=1),
    ).with_fingerprint()
    repo.add(it)

    got = repo.get(it.id)
    assert got is not None
    assert [f.value for f in got.figures] == ["27%", "3x"]
    assert got.figures[0].label == "cost reduction"
    assert got.origin_ref.anchor == "exp-2-b3" and got.origin_ref.version == 1
    assert got.kind == EvidenceKind.accomplishment  # enum reconstructed


def test_upsert_by_id_preserves_prior_verification(tmp_path):
    # Verifying, then re-adding the same id (e.g. an origin_ref refresh) keeps verified_at.
    repo = _repo(tmp_path)
    it = EvidenceItem(user_id="u3", kind=EvidenceKind.skill, skill_name="Go").with_fingerprint()
    repo.add(it)
    it.mark_verified()
    repo.add(it)
    stamp = it.verified_at
    it.origin_ref = OriginRef(section="skills", anchor="sk-9")
    repo.add(it)
    got = repo.get(it.id)
    assert got.verified is True and got.verified_at == stamp
    assert len(repo.all()) == 1  # upsert, not a second row

"""B2 — the receipt engine: snapshot, hash-chain, invariant enforcement, dedup guard, void.

The mechanics that make a receipt trustworthy: the submitted doc is snapshotted by hash (so
editing the source later can't change it), a proposed claim can never reach a receipt, a
delegated receipt carries zero unverified claims, the chain + integrity hash catch tampering,
and a duplicate submission is blocked.
"""

from __future__ import annotations

from jobsearch.engines.receipts import ReceiptEngine, ReceiptInvariantError
from jobsearch.models import (
    AnswerRecord,
    ApplicationReceipt,
    ProvenanceRecord,
    ReceiptAuthorization,
)
from jobsearch.persistence import SqlRepository, build_engine, create_schema
from jobsearch.persistence.tables import SPECS
from jobsearch.store import InMemoryRepository


class _FakeDocs:
    """A minimal DocumentStore (put/get) for snapshot tests."""
    def __init__(self):
        self.store: dict[str, tuple[bytes, str]] = {}

    def put(self, key, data, *, content_type=""):
        self.store[key] = (data, content_type)
        return key

    def get(self, key):
        return self.store.get(key)


def _engine(docs=None):
    return ReceiptEngine(repo=InMemoryRepository(), documents=docs)


def _prov():
    return ProvenanceRecord(source="greenhouse", source_url="https://x", discovered_via="search",
                            trust=85, jd_captured=True, match_score=88, readiness=80)


def _record(eng, docs=None, answers=None, delegated=False, **kw):
    base = dict(user_id="u", application_id="app1", job_id="job1", job_title="Staff Eng",
                company="Globex", channel="greenhouse", delivery_status="submitted",
                provenance=_prov(), documents=docs or [], answers=answers or [],
                authorization=ReceiptAuthorization(mode="user_approved", approved_by="user"),
                delegated=delegated)
    base.update(kw)
    return eng.record(**base)


def test_record_writes_one_receipt_with_evidence_union():
    eng = _engine()
    answers = [AnswerRecord(question="Q1", answer="A1", status="sourced", evidence_ids=["ev_1", "ev_2"]),
               AnswerRecord(question="Q2", answer="A2", status="sourced", evidence_ids=["ev_2", "ev_3"])]
    r = _record(eng, answers=answers)
    assert r.all_claims_supported is True and r.unverified_claim_count == 0
    assert r.evidence_ids == ["ev_1", "ev_2", "ev_3"]       # union, de-duped, order-preserving
    assert r.integrity_hash and len(eng.repo.find(user_id="u")) == 1


def test_snapshot_is_stable_when_the_source_changes():
    docs = _FakeDocs()
    eng = _engine(docs)
    snap = eng.snapshot_doc(doc_type="resume", doc_id="res1", version=3, title="CV",
                            text="Led the billing migration, cutting latency 40%.")
    r = _record(eng, docs=[snap])
    original_hash = r.documents[0].content_hash
    stored, _ = docs.get(r.documents[0].snapshot_ref)
    # "Edit" the live résumé — the receipt's snapshot + hash are untouched.
    assert stored.decode() == "Led the billing migration, cutting latency 40%."
    assert eng.repo.get(r.id).documents[0].content_hash == original_hash


def test_a_proposed_claim_can_never_reach_a_receipt():
    eng = _engine()
    answers = [AnswerRecord(question="Q", answer="A", status="proposed", evidence_ids=[])]
    try:
        _record(eng, answers=answers)
        assert False, "expected a ReceiptInvariantError"
    except ReceiptInvariantError as e:
        assert "proposed" in str(e)
    assert eng.repo.find(user_id="u") == []                 # nothing was written


def test_delegated_must_carry_zero_unverified_claims():
    eng = _engine()
    needs = [AnswerRecord(question="Q", answer="A", status="needs_check", evidence_ids=["ev_1"])]
    # delegated + a needs_check claim -> refused
    try:
        _record(eng, answers=needs, delegated=True,
                authorization=ReceiptAuthorization(mode="delegated", approved_by="rule", rule_id="dgr_1"))
        assert False, "expected a ReceiptInvariantError"
    except ReceiptInvariantError as e:
        assert "unverified" in str(e)
    # the same claim under a live (user_approved) submission is allowed, counted as unverified
    r = _record(eng, answers=needs, delegated=False)
    assert r.unverified_claim_count == 1 and r.all_claims_supported is True


def test_verify_catches_a_tampered_row():
    eng = _engine()
    r = _record(eng)
    assert eng.verify(r)["ok"] is True
    r.company = "Totally Different Corp"                     # tamper after write
    v = eng.verify(r)
    assert v["ok"] is False and v["integrity_ok"] is False


def test_receipts_chain_per_user():
    eng = _engine()
    r1 = _record(eng)
    r2 = _record(eng, application_id="app2", job_id="job2")
    assert r2.prev_hash == r1.integrity_hash                # the chain links forward
    assert eng.verify(r2)["chain_ok"] is True


def test_duplicate_submission_is_blocked_within_window():
    docs = _FakeDocs()
    eng = _engine(docs)
    snap = eng.snapshot_doc(doc_type="resume", doc_id="res1", version=1, title="CV", text="same body")
    answers = [AnswerRecord(question="Q", answer="A", status="sourced", evidence_ids=["ev_1"])]
    _record(eng, docs=[snap], answers=answers)
    # identical content to the same job -> duplicate
    again = eng.snapshot_doc(doc_type="resume", doc_id="res1", version=1, title="CV", text="same body")
    dup = eng.is_duplicate_submission("u", "job1", [again], answers)
    assert dup.is_duplicate is True and dup.receipt_id
    # different content -> not a duplicate
    other = eng.snapshot_doc(doc_type="resume", doc_id="res1", version=2, title="CV", text="different body")
    assert eng.is_duplicate_submission("u", "job1", [other], answers).is_duplicate is False
    # a different job -> not a duplicate
    assert eng.is_duplicate_submission("u", "job2", [again], answers).is_duplicate is False


def test_void_supersedes_without_editing_the_original():
    eng = _engine()
    r = _record(eng)
    void = eng.void(r, reason="wrong résumé version", by="user")
    assert void.voids_receipt_id == r.id and void.delivery_status == "voided"
    original = eng.repo.get(r.id)
    assert original.voided_by_id == void.id                 # back-linked
    assert original.delivery_status == "submitted"          # content untouched
    # for_application skips the voided receipt
    assert eng.for_application("u", "app1") is None


def test_receipt_round_trips_through_sql(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'rcpt.sqlite').as_posix()}")
    create_schema(engine)
    repo: SqlRepository[ApplicationReceipt] = SqlRepository(engine, SPECS["receipts"])
    eng = ReceiptEngine(repo=repo)
    answers = [AnswerRecord(question="Q", answer="A", status="sourced", evidence_ids=["ev_1"])]
    r = _record(eng, answers=answers)

    got = repo.get(r.id)
    assert got is not None
    assert got.provenance.trust == 85 and got.answers[0].evidence_ids == ["ev_1"]
    assert got.integrity_hash == r.integrity_hash
    # find by the promoted columns works
    assert repo.find(user_id="u", job_id="job1")[0].id == r.id

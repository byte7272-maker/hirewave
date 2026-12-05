"""A2.2 — auto-populate the Career Evidence Vault from the candidate's own documents.

Deterministic and offline (parsers + regex + the skills lexicon — no LLM), so it is safe
to run synchronously on résumé upload and cheap to re-run. Everything extracted is
``verified=false`` until the user confirms; stated preferences are seeded ``verified=true``.

The real work is the **upsert**, not the extraction: re-running must not destroy the user's
verification work. Each item is matched by ``(user_id, fingerprint)`` —

* no match → **created** (unverified);
* match, nothing material changed → **updated** (verification preserved, origin refreshed);
* match on a *verified* free-text claim whose wording changed materially → **reverified**
  (reset to unverified for re-confirmation);

and a résumé-sourced item that disappears from the latest extraction is marked
``origin_stale`` (a removed role may still be real) — **never deleted**.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from jobsearch.engines.assistant.document_map import build_map
from jobsearch.engines.assistant.intent import _token_overlap
from jobsearch.engines.sourcing.skills import extract_skills
from jobsearch.models import (
    EvidenceItem,
    EvidenceKind,
    EvidenceSource,
    Figure,
    OriginRef,
)
from jobsearch.models.common import utcnow
from jobsearch.models.resume_schema import _section_of, _unbold, parse_resume_markdown
from jobsearch.store import Repository

#: Caps so a pathological document can't flood the vault.
_MAX_SKILLS = 40
_MAX_BULLETS = 60
#: A verified free-text claim whose wording drifts below this overlap is sent back to the
#: verify queue (the identity key ignores numbers, so this catches real rewording).
_REVERIFY_OVERLAP = 0.8
#: Kinds whose identity is the free-text claim — the only ones that can "reverify".
_TEXT_KINDS = {EvidenceKind.accomplishment, EvidenceKind.project, EvidenceKind.star_story}

#: Quantified-accomplishment detector: percent, money, multiplier, then a bare number (last,
#: weakest). A bullet with ≥1 figure is strong evidence (Readiness + A2.4 prefer quantified).
_FIGURE_RE = re.compile(
    r"(?P<pct>\d{1,3}(?:\.\d+)?\s?%)"
    r"|(?P<usd>\$\s?\d[\d,]*(?:\.\d+)?\s?[kKmMbB]?)"
    r"|(?P<mult>\d+(?:\.\d+)?\s?[x×])"
    r"|(?P<num>\b\d[\d,]{1,}\b)"
)
_UNIT = {"pct": "percent", "usd": "usd", "mult": "multiplier", "num": "count"}
#: Bullet-leading action verbs — dropped from a figure's label so "Reduced costs 27%"
#: labels as "costs", not "reduced costs".
_LABEL_STOP = frozenset((
    "a", "an", "the", "by", "of", "to", "in", "for", "and", "with", "over", "up", "down",
    "reduced", "cut", "grew", "increased", "decreased", "drove", "improved", "raised",
    "saved", "boosted", "led", "managed", "built", "delivered", "achieved", "generated",
    "launched", "expanded", "scaled", "lowered", "slashed", "around", "about", "nearly",
))


#: Split a certification line into (name, issuer): "AWS SA — Amazon", "AWS SA, Amazon",
#: "AWS SA (Amazon)". No separator → the whole line is the credential, issuer blank.
_CERT_SPLIT_RE = re.compile(r"\s+[—–-]\s+|\s*\(|,\s+")


def _certifications(text: str) -> list[tuple[str, str]]:
    """Scan the Certifications section (which the structured parser ignores) for entries.
    Returns (credential, issuer) pairs."""
    out: list[tuple[str, str]] = []
    in_section = False
    for raw in (text or "").split("\n"):
        canon, _rest = _section_of(raw)
        if canon is not None:
            in_section = canon in ("certifications", "certificates")
            continue
        if not in_section:
            continue
        line = _unbold(raw.strip().lstrip("-*•‣ ").strip())
        if not line:
            continue
        parts = _CERT_SPLIT_RE.split(line, maxsplit=1)
        name = parts[0].strip()
        issuer = parts[1].strip().rstrip(")").strip() if len(parts) > 1 else ""
        if name:
            out.append((name, issuer))
    return out


def _figures(text: str) -> list[Figure]:
    """Extract quantified figures from a bullet, each with a unit and a best-effort label
    (the noun words right before the number)."""
    out: list[Figure] = []
    for m in _FIGURE_RE.finditer(text or ""):
        branch = m.lastgroup or "num"
        raw = m.group(0).strip()
        # Label: up to three words preceding the figure, minus verbs/stopwords.
        before = (text[: m.start()]).strip()
        words = re.findall(r"[A-Za-z][A-Za-z\-]*", before)[-4:]
        label_words = [w for w in words if w.lower() not in _LABEL_STOP]
        out.append(Figure(
            value=re.sub(r"\s+", "", raw),
            unit=_UNIT.get(branch, ""),
            label=" ".join(label_words[-3:]).lower(),
            raw=raw,
        ))
    return out


@dataclass
class EvidenceSyncResult:
    """The outcome of a sync pass — the counts the UI recites ("3 new facts to verify, 1 changed")."""

    created: int = 0
    updated: int = 0
    reverified: int = 0
    stale: int = 0
    items: list[EvidenceItem] = field(default_factory=list)

    def _bump(self, status: str) -> None:
        setattr(self, status, getattr(self, status) + 1)

    @property
    def total(self) -> int:
        return self.created + self.updated + self.reverified

    def message(self) -> str:
        parts: list[str] = []
        if self.created:
            parts.append(f"{self.created} new fact{'s' if self.created != 1 else ''} to verify")
        if self.reverified:
            parts.append(f"{self.reverified} changed")
        if self.stale:
            parts.append(f"{self.stale} no longer in your résumé")
        return ", ".join(parts) or "No changes"


class EvidenceEngine:
    """Extract + upsert evidence from the candidate's documents, preserving verifications."""

    #: The order kinds are presented in the vault (most load-bearing first).
    _KIND_ORDER = [
        EvidenceKind.employment, EvidenceKind.accomplishment, EvidenceKind.project,
        EvidenceKind.skill, EvidenceKind.certification, EvidenceKind.education,
        EvidenceKind.star_story, EvidenceKind.screening_answer, EvidenceKind.preference,
    ]

    def __init__(self, repo: Repository[EvidenceItem]) -> None:
        self.evidence = repo

    # -- vault CRUD (A2.3) -------------------------------------------------
    def list_for(self, user_id: str) -> list[EvidenceItem]:
        return self.evidence.find(user_id=user_id)

    def grouped(self, user_id: str) -> list[tuple[EvidenceKind, list[EvidenceItem]]]:
        """Items grouped by kind (in a stable presentation order), verified first within
        each group, then freshest. Empty groups are omitted."""
        items = self.list_for(user_id)
        buckets: dict[EvidenceKind, list[EvidenceItem]] = {}
        for it in items:
            buckets.setdefault(it.kind, []).append(it)
        out: list[tuple[EvidenceKind, list[EvidenceItem]]] = []
        for kind in self._KIND_ORDER:
            group = buckets.get(kind)
            if not group:
                continue
            # Stable sort, lowest priority first: newest-updated, then verified & live on top.
            group.sort(key=lambda i: i.updated_at, reverse=True)
            group.sort(key=lambda i: (not i.verified, i.origin_stale))
            out.append((kind, group))
        return out

    def get_owned(self, item_id: str, user_id: str) -> Optional[EvidenceItem]:
        """The item if it exists AND belongs to the user; else None. Distinguishing
        not-found from not-owned (403 vs 404) is the caller's job via :meth:`get_any`."""
        it = self.evidence.get(item_id)
        return it if (it is not None and it.user_id == user_id) else None

    def get_any(self, item_id: str) -> Optional[EvidenceItem]:
        return self.evidence.get(item_id)

    def add_manual(
        self, user_id: str, *, kind: EvidenceKind, text: str = "",
        figures: Optional[list[Figure]] = None, verified: bool = True, **structured,
    ) -> EvidenceItem:
        """Add an item the user typed themselves. A manual add IS the user's own statement,
        so it defaults to verified (``user_attested``) — the same "approval is verification"
        rule A2.4 relies on; pass ``verified=False`` to stage it instead."""
        item = EvidenceItem(
            user_id=user_id, kind=kind, text=text, figures=list(figures or []),
            source=EvidenceSource.user_attested if verified else EvidenceSource.manual,
            **{k: v for k, v in structured.items() if v},
        )
        if verified:
            item.mark_verified()
        item.with_fingerprint()
        self.evidence.add(item)
        return item

    def edit(self, item: EvidenceItem, patch: dict) -> EvidenceItem:
        """Apply a partial edit (only the provided fields). Editing an identity field
        recomputes the fingerprint; toggling ``verified`` stamps/clears ``verified_at``."""
        identity_fields = {"text", "company", "title", "skill_name", "credential",
                           "issuer", "question"}
        touched_identity = False
        for field_name in ("text", "company", "title", "start", "end", "skill_name",
                            "credential", "issuer", "question"):
            if field_name in patch and patch[field_name] is not None:
                setattr(item, field_name, patch[field_name])
                if field_name in identity_fields:
                    touched_identity = True
        if patch.get("figures") is not None:
            item.figures = [f if isinstance(f, Figure) else Figure(**f) for f in patch["figures"]]
        if "verified" in patch and patch["verified"] is not None:
            if patch["verified"]:
                item.mark_verified()
            else:
                item.verified = False
                item.verified_at = None
                item.verified_by = ""
        if touched_identity:
            item.with_fingerprint()
        item.updated_at = utcnow().isoformat()
        self.evidence.add(item)
        return item

    def delete(self, item_id: str) -> bool:
        return self.evidence.delete(item_id)

    def attest(
        self, user_id: str, text: str, *, kind: EvidenceKind = EvidenceKind.accomplishment,
        figures: Optional[list[Figure]] = None, **structured,
    ) -> EvidenceItem:
        """Mint a verified ``user_attested`` item from a user statement or an approved line
        (A2.4). This is the user making something true about their own history — approval is
        the verification — so the item is ``verified=true`` from birth."""
        return self.add_manual(user_id, kind=kind, text=text, figures=figures,
                               verified=True, **structured)

    # -- public ------------------------------------------------------------
    def sync_from_resume(self, user_id: str, resume, *, profile=None) -> EvidenceSyncResult:
        """Extract evidence from a résumé (and, if given, the profile's stated preferences)
        and upsert it, preserving prior verifications. Marks résumé-sourced items that have
        vanished as stale. No-op on an empty résumé."""
        result = EvidenceSyncResult()
        text = getattr(resume, "rendered_text", "") or ""
        if not text.strip():
            return result

        extracted = self._extract_from_resume(user_id, resume, text)
        if profile is not None:
            extracted += self._extract_preferences(user_id, profile)

        seen: set[str] = set()
        for item in extracted:
            item.with_fingerprint()
            if item.fingerprint in seen:
                continue  # intra-document duplicate (e.g. a skill named twice)
            seen.add(item.fingerprint)
            status, saved = self._upsert(item)
            result._bump(status)
            result.items.append(saved)

        result.stale = self._mark_stale(user_id, seen)
        return result

    # -- extraction --------------------------------------------------------
    def _extract_from_resume(self, user_id: str, resume, text: str) -> list[EvidenceItem]:
        data = parse_resume_markdown(text)
        doc_id = getattr(resume, "id", "")
        items: list[EvidenceItem] = []

        # Employment — one per role, identity = company + title (from the structured parse).
        for w in data.work:
            if not (w.name or w.position):
                continue
            items.append(EvidenceItem(
                user_id=user_id, kind=EvidenceKind.employment, source=EvidenceSource.resume,
                company=w.name, title=w.position, start=w.startDate, end=w.endDate,
                text=(f"{w.position} at {w.name}".strip(" at ") or w.name or w.position),
                origin_ref=OriginRef(doc_type="resume", doc_id=doc_id, section="experience"),
            ))

        # Accomplishments — the analyzed bullets under Experience/Projects (build_map gives
        # each a stable anchor + figure analysis). Capped.
        bullets = 0
        for sec in build_map(text).get("sections", []):
            if sec.get("canon") not in ("experience", "projects"):
                continue
            for blk in sec.get("blocks", []):
                if blk.get("kind") != "bullet" or bullets >= _MAX_BULLETS:
                    continue
                btext = (blk.get("text") or "").strip()
                if len(btext) < 4:
                    continue
                bullets += 1
                items.append(EvidenceItem(
                    user_id=user_id, kind=EvidenceKind.accomplishment, source=EvidenceSource.resume,
                    text=btext, figures=_figures(btext),
                    origin_ref=OriginRef(doc_type="resume", doc_id=doc_id,
                                         section=sec.get("canon", ""), anchor=blk.get("id", "")),
                ))

        # Skills — lexicon over the whole text, merged with any structured skill names. Capped.
        skill_names: list[str] = list(extract_skills(text, limit=_MAX_SKILLS))
        for s in data.skills:
            if s.name:
                skill_names.append(s.name)
        seen_sk: set[str] = set()
        for name in skill_names:
            key = name.strip().lower()
            if not key or key in seen_sk or len(seen_sk) >= _MAX_SKILLS:
                continue
            seen_sk.add(key)
            items.append(EvidenceItem(
                user_id=user_id, kind=EvidenceKind.skill, source=EvidenceSource.resume,
                skill_name=name.strip(), text=name.strip(),
                origin_ref=OriginRef(doc_type="resume", doc_id=doc_id, section="skills"),
            ))

        # Education — credential + issuer.
        for e in data.education:
            credential = (e.studyType or e.area).strip()
            if not (credential or e.institution):
                continue
            items.append(EvidenceItem(
                user_id=user_id, kind=EvidenceKind.education, source=EvidenceSource.resume,
                credential=credential, issuer=e.institution, start=e.startDate, end=e.endDate,
                text=" ".join(x for x in [credential, e.area if e.area != credential else "",
                                          "—" if e.institution else "", e.institution] if x).strip(" —"),
                origin_ref=OriginRef(doc_type="resume", doc_id=doc_id, section="education"),
            ))

        # Certifications — scanned from the cert section (the structured parser skips it).
        for name, issuer in _certifications(text):
            items.append(EvidenceItem(
                user_id=user_id, kind=EvidenceKind.certification, source=EvidenceSource.resume,
                credential=name, issuer=issuer,
                text=f"{name}" + (f" ({issuer})" if issuer else ""),
                origin_ref=OriginRef(doc_type="resume", doc_id=doc_id, section="certifications"),
            ))

        # Projects — the project entries themselves (bullets already became accomplishments).
        for p in data.projects:
            if not p.name:
                continue
            items.append(EvidenceItem(
                user_id=user_id, kind=EvidenceKind.project, source=EvidenceSource.resume,
                title=p.name, text=(f"{p.name}: {p.description}".strip(": ") if p.description else p.name),
                origin_ref=OriginRef(doc_type="resume", doc_id=doc_id, section="projects"),
            ))
        return items

    def _extract_preferences(self, user_id: str, profile) -> list[EvidenceItem]:
        """The profile's stated preferences — already user-stated, so seeded verified=true."""
        prefs = getattr(profile, "preferences", None)
        if prefs is None:
            return []
        out: list[EvidenceItem] = []

        def _pref(text: str) -> None:
            it = EvidenceItem(
                user_id=user_id, kind=EvidenceKind.preference, source=EvidenceSource.manual,
                text=text, verified=True, verified_by="user",
                verified_at=utcnow().isoformat(),
            )
            out.append(it)

        sal = prefs.salary_range
        if sal and (sal.minimum is not None or sal.maximum is not None):
            lo = f"${sal.minimum:,}" if sal.minimum is not None else ""
            hi = f"${sal.maximum:,}" if sal.maximum is not None else ""
            span = " – ".join(x for x in [lo, hi] if x)
            _pref(f"Target salary: {span}")
        if prefs.target_locations:
            _pref("Target locations: " + ", ".join(prefs.target_locations))
        _pref("Open to remote work" if prefs.remote_ok else "Prefers on-site / hybrid work")
        if prefs.seniority:
            _pref(f"Seniority: {prefs.seniority}")
        if prefs.target_roles:
            _pref("Target roles: " + ", ".join(prefs.target_roles))
        return out

    # -- upsert / stale ----------------------------------------------------
    def _upsert(self, item: EvidenceItem) -> tuple[str, EvidenceItem]:
        existing = self.evidence.find(user_id=item.user_id, fingerprint=item.fingerprint)
        match = existing[0] if existing else None
        if match is None:
            self.evidence.add(item)
            return "created", item

        reverified = False
        if (match.verified and item.kind in _TEXT_KINDS
                and _token_overlap(match.text, item.text) < _REVERIFY_OVERLAP):
            match.verified = False
            match.verified_at = None
            match.verified_by = ""
            reverified = True

        # Refresh the mutable fields; a re-extracted item is live again (not stale).
        match.text = item.text or match.text
        if item.figures:
            match.figures = item.figures
        match.origin_ref = item.origin_ref
        match.origin_stale = False
        for f in ("company", "title", "start", "end", "skill_name", "credential", "issuer", "question"):
            val = getattr(item, f)
            if val and not getattr(match, f):
                setattr(match, f, val)
        match.updated_at = utcnow().isoformat()
        self.evidence.add(match)
        return ("reverified" if reverified else "updated"), match

    def _mark_stale(self, user_id: str, seen_fingerprints: set[str]) -> int:
        """Résumé-sourced items absent from this extraction are marked stale (not deleted)."""
        count = 0
        for it in self.evidence.find(user_id=user_id, source=EvidenceSource.resume):
            if it.fingerprint not in seen_fingerprints and not it.origin_stale:
                it.origin_stale = True
                it.updated_at = utcnow().isoformat()
                self.evidence.add(it)
                count += 1
        return count

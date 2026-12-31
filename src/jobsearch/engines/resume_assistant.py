"""ResumeAssistant — review a résumé and revise it under prompt control.

Two capabilities:

* ``review`` — deterministic-first analysis (like the vocabulary analyzer): a
  0-100 score, strengths, and concrete suggested changes, plus (if a target job
  is given) the job keywords the résumé is missing. Works fully offline; an LLM,
  when present, adds a natural one-paragraph summary.
* ``revise`` — a prompt-controlled rewrite: the user says what they want ("make
  it more concise", "emphasise leadership", "tailor to a PM role") and the LLM
  rewrites the résumé grounded strictly in its existing facts, never inventing
  employers, titles, or metrics. Returns a *preview* to review before applying.
"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

from jobsearch.llm import LLMProvider, build_llm, build_premium_llm
from jobsearch.engines.sourcing.skills import extract_skills
from jobsearch.models import (
    CoverLetter,
    CoverLetterData,
    CoverLetterReview,
    CoverLetterRevision,
    GrowthRecommendation,
    JobPosting,
    QualityRating,
    Resume,
    ResumeBasics,
    ResumeData,
    ResumeReview,
    ResumeRevision,
    ResumeSkill,
    ResumeSuggestion,
    ResumeTemplateStyle,
    ResumeWork,
    StrengthenPlan,
)


def _extract_json(text: str) -> str:
    """Pull a JSON object out of an LLM reply (strips ``` fences / prose around it)."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start != -1 and end != -1 else text


#: Lead-in fragments a user wraps a bullet request in — stripped (repeatedly, from the front)
#: so the deterministic draft is ABOUT the subject matter, not an echo of the meta-instruction
#: ("one of the bullets should mention X" -> "X"). Order doesn't matter; the loop repeats.
_BULLET_META_LEADINS = [
    r"please|kindly|can you|could you|would you|i'?d like(?:\s+you)?(?:\s+to)?|"
    r"i\s+want(?:\s+you)?(?:\s+to)?|i\s+need(?:\s+you)?(?:\s+to)?|let'?s|go\s+ahead\s+and",
    r"make\s+sure|ensure|be\s+sure|it'?s\s+important|don'?t\s+forget",
    r"add|write|create|include|give\s+me|make|draft|generate|put\s+in|insert|craft|compose",
    r"at\s+least\s+one|one\s+of|a|an|one|another|the|some|each|every",
    r"new|additional|extra|strong|good|great",
    r"bullets?|bullet\s+points?|points?|lines?|items?|entries?",
    r"should|shall|must|needs?\s+to|has\s+to|have\s+to|can|could|will|would|to",
    r"mentions?|includes?|covers?|highlights?|showcases?|shows?|displays?|references?|"
    r"notes?|address(?:es)?|calls?\s+out|speaks?\s+to|talks?\s+about|emphasi[sz]es?|"
    r"focus(?:es)?\s+on|describes?|details?|says?|states?|conveys?|demonstrates?|"
    r"reflects?|captures?|about|that|which|how|of|on|regarding|re|for",
]
_BULLET_META_RE = re.compile(
    r"^\s*(?:" + "|".join(_BULLET_META_LEADINS) + r")\b[\s:,\-]*", re.I)


def _bullet_subject(instruction: str) -> str:
    """Strip meta-framing off a bullet request so a deterministic draft is ABOUT the subject,
    not a literal echo. "one of the bullets need to mention 24x7 data centers and NOC
    coordination" -> "24x7 data centers and NOC coordination". Returns "" if nothing is left."""
    s = (instruction or "").strip()
    for _ in range(12):  # peel lead-ins one at a time until stable (bounded)
        nxt = _BULLET_META_RE.sub("", s, count=1).strip()
        if nxt == s:
            break
        s = nxt
    return s


def _extract_json_array(text: str) -> str:
    """Pull a JSON array out of an LLM reply (strips ``` fences / prose around it)."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("["), text.rfind("]")
    return text[start:end + 1] if start != -1 and end != -1 else text


def _coerce_edits(data) -> list[dict]:
    """Validate/normalize an LLM edit array into [{action, section, before, after,
    rationale}] — drops malformed items; add needs `after`, remove needs `before`,
    reword needs both. Capped at 20."""
    edits: list[dict] = []
    for d in data if isinstance(data, list) else []:
        if not isinstance(d, dict):
            continue
        action = str(d.get("action", "")).lower().strip()
        if action not in ("add", "remove", "reword"):
            continue
        before = str(d.get("before", "") or "").strip()
        after = str(d.get("after", "") or "").strip()
        if (action == "add" and not after) or (action == "remove" and not before) \
                or (action == "reword" and not (before and after)):
            continue
        edits.append({
            "action": action,
            "section": str(d.get("section", "") or "").strip()[:60],
            "before": before,
            "after": after,
            "rationale": str(d.get("rationale", "") or "").strip()[:200],
        })
    return edits[:20]


def _dedupe_points(points: list[str]) -> list[str]:
    """De-duplicate points case-insensitively while preserving order."""
    seen: set[str] = set()
    out: list[str] = []
    for p in points:
        key = " ".join(p.lower().split())
        if key and key not in seen:
            seen.add(key)
            out.append(p.strip())
    return out


# Evidence extraction is CHUNKED so a large paste is processed in full instead of being
# silently truncated. Each chunk stays well under the model's input budget, and chunks
# split on paragraph/line boundaries so a point is never cut in half.
_EVIDENCE_CHUNK = 5000       # chars of pasted notes per extraction call
_EVIDENCE_MAX_CHUNKS = 16    # safety cap (~80k chars) against pathological input
# Total wall-clock budget (seconds) for LLM extraction across chunks. Once exceeded,
# remaining chunks are split deterministically (no LLM) so a big paste on a slow provider
# can't stack many per-call timeouts into minutes of waiting.
_EVIDENCE_LLM_BUDGET_S = 45.0
# Appended to every evidence prompt so the user's external AI returns concise,
# paste-ready output that imports cleanly (short lines, no markdown, bounded length).
_EVIDENCE_FORMAT = (
    "Format the answer to paste back cleanly: one short line per item, no preamble, "
    "headings, tables, or markdown; strongest items first; and keep the whole response "
    "under ~400 words so it imports without being cut off."
)


def _evidence_split(text: str) -> list[str]:
    """Deterministic (no-LLM) extraction: one point per non-trivial line, bullet markers
    stripped, de-duplicated. The fallback for a failed/slow LLM extraction."""
    lines = [re.sub(r"^[\-\*•‣●\d\.\)\(\s]+", "", ln).strip() for ln in (text or "").splitlines()]
    return _dedupe_points([ln for ln in lines if len(ln) > 8])


def _chunk_text(text: str, size: int) -> list[str]:
    """Split ``text`` into ``<=size`` chunks on paragraph/line boundaries, hard-slicing
    only a single line longer than ``size``. Never returns empty chunks."""
    text = (text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    chunks: list[str] = []
    buf = ""

    def flush() -> None:
        nonlocal buf
        if buf.strip():
            chunks.append(buf.strip())
        buf = ""

    def add(piece: str, sep: str) -> None:
        nonlocal buf
        if buf and len(buf) + len(sep) + len(piece) > size:
            flush()
        buf = f"{buf}{sep}{piece}" if buf else piece

    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if len(block) <= size:
            add(block, "\n\n")
            continue
        for line in block.splitlines():  # a too-long block -> split by lines
            if len(line) <= size:
                add(line, "\n")
            else:  # a single line longer than a chunk -> hard-slice it
                for i in range(0, len(line), size):
                    add(line[i:i + size], "\n")
    flush()
    return chunks


# Evidence clustering: group related points into themes so the user works with a few
# overarching concepts instead of many line-by-line facts.
_CLUSTER_STOP = set(
    "the a an and or of to in for with on at by from as is are was were be been being this "
    "that these those my our your their his her its it i we you they them he she have has had "
    "will would can could do did done made make work worked using used into over under across "
    "team teams role roles".split()
)


def _sig_words(s: str) -> set[str]:
    """Significant (4+ letter, non-stopword) tokens of a point, for overlap clustering."""
    return {w for w in re.findall(r"[a-z]{4,}", (s or "").lower()) if w not in _CLUSTER_STOP}


def _cluster_points_fallback(points: list[str], *, min_overlap: int = 2, max_groups: int = 14) -> list[dict]:
    """Deterministic grouping (no LLM): greedily merge points that share significant
    words; the group's statement is its most-quantified/longest point (a representative,
    not a true synthesis — the LLM path does the real synthesis)."""
    groups: list[dict] = []
    for p in points:
        w = _sig_words(p)
        best, best_ov = None, 0
        for g in groups:
            ov = len(w & g["words"])
            if ov > best_ov:
                best, best_ov = g, ov
        if best is not None and best_ov >= min_overlap:
            best["points"].append(p)
            best["words"] |= w
        else:
            groups.append({"words": set(w), "points": [p]})

    def _mk(pts: list[str], theme: str) -> dict:
        pts = _dedupe_points(pts)
        return {"theme": theme, "points": pts,
                "summary": max(pts, key=lambda p: (len(_METRIC_RE.findall(p)), len(p)))}

    ranked = sorted(groups, key=lambda g: -len(g["points"]))
    # Keep the largest groups within the cap; never DROP points -- fold any overflow
    # groups into one "Additional highlights" group so nothing is silently lost.
    kept = ranked if len(ranked) <= max_groups else ranked[:max_groups - 1]
    out = [_mk(g["points"], ", ".join(sorted(g["words"])[:3]).title() or "Highlights") for g in kept]
    overflow = ranked[max_groups - 1:] if len(ranked) > max_groups else []
    if overflow:
        out.append(_mk([p for g in overflow for p in g["points"]], "Additional highlights"))
    return out


def _coerce_groups(data, source_points: list[str]) -> list[dict]:
    """Validate an LLM cluster array into [{theme, summary, points}] — drops items with no
    summary, prefers verbatim source wording for the supporting points, caps at 14 groups."""
    src = {p.lower(): p for p in source_points}
    groups: list[dict] = []
    for d in data if isinstance(data, list) else []:
        if not isinstance(d, dict):
            continue
        summary = str(d.get("summary", "") or "").strip()
        if not summary:
            continue
        raw = d.get("points") or []
        pts = [src.get(str(p).strip().lower(), str(p).strip())
               for p in (raw if isinstance(raw, list) else []) if str(p).strip()]
        groups.append({
            "theme": (str(d.get("theme", "") or "").strip()[:80] or "Highlights"),
            "summary": summary,
            "points": _dedupe_points(pts),
        })
        if len(groups) >= 14:
            break
    return groups


def _focus_points_block(focus_points: Optional[list[str]]) -> str:
    """Render review points into a prompt block so the improvement targets the exact
    weaknesses the on-screen AI summary raised. Empty when there are no points."""
    pts = [p.strip() for p in (focus_points or []) if p and p.strip()]
    if not pts:
        return ""
    bullets = "\n".join(f"- {p}" for p in pts[:8])
    return (
        "\nPrioritize fixing these specific issues identified in the resume review "
        "(address each one directly):\n" + bullets
    )


def _ideas_block(points: Optional[list[str]]) -> str:
    """Render the candidate's own topics/ideas into a prompt block so each is
    integrated into the document (not dropped). Empty when there are none."""
    pts = [p.strip() for p in (points or []) if p and p.strip()]
    if not pts:
        return ""
    bullets = "\n".join(f"- {p}" for p in pts[:20])
    return (
        "\nAdditional points the candidate wants incorporated (integrate EACH into the "
        "most relevant section, polished into a strong bullet; do not drop any):\n" + bullets
    )


def _grade(score: int) -> str:
    """Letter grade for a 0-100 quality score (recruiter-style banding)."""
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


def _rating(standard: str, score: int, note: str) -> QualityRating:
    score = max(0, min(100, int(score)))
    return QualityRating(standard=standard, score=score, grade=_grade(score), note=note)

# Harsh, criticism-sounding phrasings → warm, constructive equivalents. People read
# "fails"/"lacks"/"poor" as judgment, not help, so we never show them. Curated to
# reword the actual criticism (e.g. "is weak") without touching neutral descriptors
# (e.g. "weak verbs"), so advice stays specific but encouraging.
_SOFTEN_SUBS = [
    (re.compile(r"\bfails to\b", re.I), "could"),
    (re.compile(r"\bfail to\b", re.I), "could"),
    (re.compile(r"\bfailing to\b", re.I), "missing the chance to"),
    (re.compile(r"\bfailure to\b", re.I), "chance to"),
    (re.compile(r"\byou fail\b", re.I), "you could"),
    (re.compile(r"\bit fails\b", re.I), "it could"),
    (re.compile(r"\bviolates\b", re.I), "could better follow"),
    (re.compile(r"\bviolate\b", re.I), "could better follow"),
    (re.compile(r"\bviolating\b", re.I), "not fully following"),
    (re.compile(r"\blacks\b", re.I), "would be stronger with"),
    (re.compile(r"\blacking\b", re.I), "an opportunity to add"),
    (re.compile(r"\b(is|are|seems?) (too )?weak\b", re.I), r"\1 an opportunity to strengthen"),
    (re.compile(r"\b(is|are) poor\b", re.I), r"\1 an opportunity to strengthen"),
    # Bare "weak"/"poor" as a descriptor ("weak phrases", "poor wording") → neutral.
    (re.compile(r"\bweak\b", re.I), "generic"),
    (re.compile(r"\bpoor\b", re.I), "generic"),
    (re.compile(r"\bpoorly\b", re.I), "less effectively"),
    (re.compile(r"\b(is|are) bad\b", re.I), r"\1 an opportunity to improve"),
    (re.compile(r"\bno impact\b", re.I), "room to show more impact"),
]


def soften_tone(text: str) -> str:
    """Reword harsh criticism into warm, constructive language for anything the user
    reads (reviews, summaries, advice). Keeps the point; drops the judgment."""
    out = text or ""
    for pat, repl in _SOFTEN_SUBS:
        out = pat.sub(repl, out)
    return out


_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*")
_METRIC_RE = re.compile(r"\d|%|\$")

# Impact-looking figures (percentages, money, multipliers, 3+-digit counts) — the
# fabrication-prone numbers in a résumé. Bare 4-digit years are excluded in
# _impact_figures so dates don't count as metrics.
_FIGURE_RE = re.compile(
    r"\$\s?\d[\d,]*(?:\.\d+)?[kKmMbB]?"      # $2,000  $2M  $1.5k
    r"|\d[\d,]*(?:\.\d+)?\s?%"                # 40%  12.5 %
    r"|\b\d+(?:\.\d+)?\s?[xX]\b"             # 3x  2.5x
    r"|\b\d[\d,]{2,}(?:\.\d+)?\b"            # 1,200  1200  50000 (>=3 digits)
)


def _norm_fig(tok: str) -> str:
    return tok.strip().lower().replace(" ", "").replace(",", "")


def _is_year(tok: str) -> bool:
    core = tok.strip().replace(",", "")
    return core.isdigit() and len(core) == 4 and 1900 <= int(core) <= 2099


def _impact_figures(text: str) -> set[str]:
    """Normalised set of impact-looking figures in ``text`` (years excluded)."""
    out: set[str] = set()
    for m in _FIGURE_RE.finditer(text or ""):
        raw = m.group(0)
        if _is_year(raw):
            continue
        out.add(_norm_fig(raw))
    return out


def _introduced_figures(base: str, preview: str) -> list[str]:
    """Impact figures present in ``preview`` but NOT in ``base`` — i.e. numbers a
    rewrite introduced, which the user must verify (a structural fabrication check,
    not reliance on the prompt). Returns them in their preview display form."""
    base_figs = _impact_figures(base)
    out: list[str] = []
    seen: set[str] = set()
    for m in _FIGURE_RE.finditer(preview or ""):
        raw = m.group(0).strip()
        if _is_year(raw):
            continue
        n = _norm_fig(raw)
        if n in base_figs or n in seen:
            continue
        seen.add(n)
        out.append(raw)
    return out


def _unbacked_skills(base: str, preview: str, known_skills: list[str]) -> list[str]:
    """Concrete skills the rewrite surfaced that are neither in the original résumé nor in the
    candidate's confirmed-skills list — the structural companion to _introduced_figures for the
    relaxed (skill-surfacing) revise. Keeps 'never claim a skill you don't have' honest even
    though the prompt now permits surfacing confirmed skills."""
    from jobsearch.engines.sourcing.skills import extract_skills

    allowed = {s.strip().lower() for s in (known_skills or []) if s.strip()}
    allowed |= {s.lower() for s in extract_skills(base or "", limit=60)}
    out: list[str] = []
    seen: set[str] = set()
    for s in extract_skills(preview or "", limit=60):
        k = s.lower()
        if k in allowed or k in seen:
            continue
        seen.add(k)
        out.append(s)
    return out


def _ensure_skills_listed(preview: str, must_list: list[str]) -> str:
    """Deterministically guarantee each skill in ``must_list`` appears in the résumé — the model is
    only ~2/3 reliable at following the 'list these' directive, so we don't leave a genuinely-
    qualified, confirmed skill off by chance. Only adds skills already confirmed-and-required
    (honest, no fabrication); injects just the ones missing, into the Skills section (or a new one)."""
    text = preview or ""
    if not must_list:
        return text
    missing = [s for s in must_list
               if not re.search(rf"(?<![A-Za-z0-9]){re.escape(s)}(?![A-Za-z0-9])", text, re.I)]
    if not missing:
        return text
    line = "- " + ", ".join(missing)
    m = re.search(r"(?mi)^##\s*(?:technical\s+)?skills[^\n]*\n(?:\s*\n)?", text)
    if m:
        return text[: m.end()] + line + "\n" + text[m.end():]
    return text.rstrip() + "\n\n## Skills\n\n" + line + "\n"


def _role_relevant_confirmed(job, known_skills: list[str]) -> list[str]:
    """Skills the job requires AND the candidate has confirmed — the ones a tailor should make sure
    end up in the Skills section (honest, and what ATS scans). Preserves the confirmed display form."""
    if not job or not known_skills:
        return []
    from jobsearch.engines.generation.ats import effective_requirements, requirement_keywords

    req = {k.lower() for k in requirement_keywords(
        effective_requirements(getattr(job, "requirements", []) or [],
                               getattr(job, "description", "") or ""))}
    out: list[str] = []
    seen: set[str] = set()
    for s in known_skills:
        k = (s or "").strip().lower()
        if k in req and k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _revise_system(known_skills: list[str]) -> str:
    """The revise system prompt. With confirmed skills, relax the 'only facts present' clause to
    permit surfacing those skills (but nothing beyond them)."""
    if not known_skills:
        return _REVISE_SYSTEM
    return _REVISE_SYSTEM.replace(
        "using ONLY facts already present -- never invent employers, "
        "titles, dates, metrics, or skills.",
        "using facts present in the resume OR the candidate's confirmed skills listed in the prompt "
        "-- you MAY surface those confirmed skills where the role calls for them, but never invent "
        "employers, titles, dates, metrics, or any skill outside the resume and that confirmed list.",
    )
# An opening salutation on its own line: "Dear ...", "To whom it may concern",
# "Hello ...", "Hi ...", "Greetings". Anchored to a line start so a "dear" buried
# mid-sentence doesn't count.
_SALUTATION_RE = re.compile(
    r"(?mi)^\s*(?:dear\b|to whom it may concern|hello\b|hi\b|greetings\b)"
)
# First-person pronouns (resumes should be pronoun-free) + contact + section signals.
_PRONOUN_RE = re.compile(r"\b(i|me|my|myself|mine)\b", re.IGNORECASE)
_CONTACT_RE = re.compile(r"[\w.+-]+@[\w-]+\.\w+|\+?\d[\d\s().\-]{7,}\d")  # email or phone
_SECTION_HINTS = {
    "experience": ["experience", "employment", "work history", "professional background"],
    "education": ["education", "b.s.", "b.a.", "m.s.", "mba", "bachelor", "master", "ph.d", "degree"],
    "skills": ["skills", "technologies", "competencies", "technical proficienc"],
}


def _ats_flags(text: str, lines: list[str]) -> list[str]:
    """ATS-parseability red flags (adapted from the ats-screener rubric): layout that
    breaks single-column parsers, or filler that wastes space."""
    low = text.lower()
    flags: list[str] = []
    if sum(1 for ln in lines if ln.count(" | ") >= 2) or "\t" in text:
        flags.append("multi-column or tabbed layout (breaks ATS parsers)")
    if "references available" in low:
        flags.append("'references available' filler")
    return flags


def _missing_sections(text: str) -> list[str]:
    low = text.lower()
    missing = [name for name, hints in _SECTION_HINTS.items() if not any(h in low for h in hints)]
    if not _CONTACT_RE.search(text):
        missing.append("contact info")
    return missing
_WEAK = {
    "responsible for", "worked on", "helped with", "assisted with", "duties included",
    "in charge of", "tasked with", "involved in",
}
# Stronger alternatives for common weak words/phrases — the deterministic fallback
# for the span rephrase when no LLM is available.
_WEAK_ALTS: dict[str, list[str]] = {
    "responsible for": ["owned", "led", "drove"],
    "worked on": ["led", "built", "delivered"],
    "helped with": ["drove", "enabled", "supported"],
    "helped": ["enabled", "drove", "accelerated"],
    "made": ["built", "created", "developed"],
    "did": ["executed", "delivered", "drove"],
    "used": ["leveraged", "applied", "utilized"],
    "handled": ["managed", "owned", "resolved"],
    "improved": ["boosted", "increased", "optimized"],
    "good": ["strong", "effective", "solid"],
    "big": ["significant", "substantial", "major"],
}
_STRONG_HINT = {
    "led", "built", "drove", "launched", "delivered", "owned", "shipped", "increased",
    "reduced", "improved", "created", "designed", "scaled", "optimized", "spearheaded",
}
# Expert reviewer persona + rubric, shared by every LLM call so critique is specific
# and grounded in real hiring standards (Google XYZ formula, STAR, ATS parse rules;
# rubric dimensions adapted from the MIT-licensed ats-screener project).
_EXPERT_REVIEWER = (
    "You are a senior executive resume writer and former technical recruiter who has "
    "screened thousands of resumes. Judge by concrete standards: the XYZ formula "
    "(every accomplishment states what was done, the measurable result, and how), "
    "quantified impact, strong action verbs in the correct tense (present tense for the "
    "candidate's current role, past tense for previous roles), never 'responsible for', ATS "
    "parseability (single column, standard section headings, no tables or graphics), "
    "tight keyword alignment to the target role, no first-person pronouns, and 1-2 "
    "page length. Be specific and constructive -- cite the exact line and frame each "
    "point as a concrete opportunity to make it stronger, warmly and encouragingly. "
    "Never be harsh or discouraging; avoid words like 'fails', 'lacks', 'weak', 'poor' "
    "or 'bad' -- say what to add or strengthen instead. Skip empty praise. Plain ASCII."
)
_REVISE_SYSTEM = (
    "You are an expert resume editor. Rewrite the candidate's resume to satisfy the "
    "user's instruction, using ONLY facts already present -- never invent employers, "
    "titles, dates, metrics, or skills. Apply the XYZ formula to each bullet "
    "(accomplishment + measurable result + method), lead with strong action verbs in the "
    "correct tense (present tense for the candidate's current role, i.e. one with no end "
    "date or 'Present'; past tense for previous roles), cut first-person pronouns and "
    "filler, keep it ATS-friendly (single column, "
    "standard headings), and tighten toward 1-2 pages. "
    "Format the output as clean, consistent Markdown: the candidate name in **bold** at "
    "the top, section headings as '## SECTION' (e.g. Summary, Experience, Skills, "
    "Education), roles/titles in **bold**, and achievements as '-' bullet points. Use "
    "Markdown only for structure -- no tables or code blocks. Return only the revised resume."
)
_CHANGE_SYSTEM = (
    "You summarize the edits between two document versions for a changelog. State "
    "specifically what improved, by rubric dimension where relevant: quantified impact, "
    "action verbs, keyword alignment, ATS-friendliness, structure, length. Be concrete "
    "and concise; plain ASCII."
)
# The structure + voice of a well-formed cover letter. Injected into every
# generate/edit prompt so the AI always produces proper formatting and tight wording.
_CL_STANDARD = (
    "Format it as a proper business cover letter: (1) a SALUTATION on its own line -- "
    "'Dear Hiring Manager,' or 'Dear <name>,' when a name is known (never omit it); "
    "(2) THREE short body paragraphs -- an opening hook that names the role and company "
    "(never 'I am writing to' or 'To whom it may concern'), a middle paragraph backing "
    "ONE claim with a concrete result, and a brief closing paragraph with a call to "
    "action; (3) a courteous SIGN-OFF -- 'Sincerely,' then the candidate's name. Keep "
    "every sentence tight, active and specific: no cliches, no filler, no repetition. "
    "200-350 words total."
)
_CL_REVISE_SYSTEM = (
    "You are an expert cover-letter editor. Rewrite the cover letter to satisfy the "
    "user's instruction, using ONLY facts already present -- never invent employers, "
    "achievements, or metrics. " + _CL_STANDARD + " Return only the revised cover letter."
)
# Overused, generic cover-letter phrasing worth cutting.
_CL_CLICHES = [
    "i am writing to express my interest", "to whom it may concern", "team player",
    "hard worker", "hit the ground running", "perfect fit", "think outside the box",
    "wide range of", "detail-oriented", "self-starter", "go-getter",
]


# --- deterministic formatting edits (bold / unbold / bullets) ----------------
# Pure-formatting instructions ("unbold the Education lines", "remove the bullets
# from Skills") are handled in code rather than by the LLM: the model frequently
# leaves the Markdown markers in place or rewrites the wrong span, so a 200 "edit"
# applies nothing visible. These helpers detect such an instruction, localize it to
# the named section, and emit exact reword edits. ``format_edits`` returns ``None``
# when the instruction is NOT a formatting op, so the caller falls back to the LLM.
_FMT_OFF = re.compile(
    r"\b(remove|removing|removed|strip|stripping|stripped|take|taking|took|drop|dropping|"
    r"delete|deleting|without|normal|regular|plain|lighter|unbold|unbolded)\b"
    r"|\boff\b|get\s+rid|no\s+bold|not\s+bold|non-?bold|isn'?t\s+bold|aren'?t\s+bold",
    re.I,
)
_FMT_ALL = re.compile(r"\b(everything|all|entire|whole|document|r[eé]sum[eé]|resume|everywhere)\b", re.I)
_BULLET_RE = re.compile(r"^(\s*)[-*•‣●]\s+")
# Leading indentation + an optional bullet marker + an optional heading marker, so a
# formatting op styles the TEXT of a line and leaves its bullet/heading prefix intact.
_LINE_PREFIX_RE = re.compile(r"^(\s*(?:[-*•‣●]\s+)?(?:#{1,6}\s+)?)")
_FMT_SUMMARY = {
    "unbold": "Removed bold formatting",
    "bold": "Added bold formatting",
    "italic": "Added italic formatting",
    "unitalic": "Removed italic formatting",
    "underline": "Added underline",
    "ununderline": "Removed underline",
    "hyperlink": "Made links clickable",
    "unhyperlink": "Removed hyperlinks",
    "bullet": "Converted to bullet points",
    "unbullet": "Removed bullet points",
}
# Bare URLs / emails, for turning them into Markdown links. Each guards against
# re-linking something already inside a '](...)' Markdown link.
_HTTP_RE = re.compile(r"\bhttps?://[^\s)<>\]]+", re.I)
_WWW_RE = re.compile(r"(?<![\w@./])(www\.[^\s)<>\]]+)", re.I)
_EMAIL_LINK_RE = re.compile(r"(?<![\w.+-])([\w.+-]+@[\w-]+\.[\w.-]+)(?![\w.-])")


def _split_prefix(line: str) -> tuple[str, str]:
    """Split a line into its (indent + bullet/heading marker) prefix and the trailing
    text body, so a formatting op styles the body without disturbing the marker."""
    m = _LINE_PREFIX_RE.match(line)
    prefix = m.group(1) if m else ""
    return prefix, line[len(prefix):].rstrip()


def _auto_link(line: str) -> str:
    """Wrap bare URLs and emails on a line as Markdown links, leaving a line that
    already contains a Markdown link untouched (idempotent)."""
    if "](" in line:  # already has a Markdown link -> don't double-link
        return line
    s = _HTTP_RE.sub(lambda m: f"[{m.group(0)}]({m.group(0)})", line)
    s = _WWW_RE.sub(lambda m: f"[{m.group(1)}](https://{m.group(1)})", s)
    s = _EMAIL_LINK_RE.sub(lambda m: f"[{m.group(1)}](mailto:{m.group(1)})", s)
    return s


def _format_intent(instruction: str) -> str:
    """Classify a pure-formatting instruction as 'bold' | 'unbold' | 'italic' |
    'unitalic' | 'bullet' | 'unbullet', or '' when it is not a formatting op (the
    caller should then use the LLM)."""
    low = (instruction or "").lower()
    norm = low.replace("-", "").replace(" ", "")
    off = bool(_FMT_OFF.search(instruction or ""))
    # Bold / weight.
    if "bold" in low or "unbold" in norm:
        return "unbold" if (off or "unbold" in norm) else "bold"
    if ("weight" in low or "font" in low) and any(
        w in low for w in ("normal", "regular", "plain", "lighter", "un-bold", "unbold")
    ):
        return "unbold"
    # Italic / emphasis (Markdown emphasis `*…*` renders italic; "strong" is bold).
    if any(w in low for w in (
        "italic", "italics", "italicize", "italicise", "italicized", "italicised",
        "emphasize", "emphasise", "emphasis", "emphasized", "emphasised",
    )):
        if off or "deemphasi" in norm or "unemphasi" in norm or "unitalic" in norm:
            return "unitalic"
        return "italic"
    # Underline (Markdown has none -> inline <u></u>).
    if "underline" in low or "ununderline" in norm:
        return "ununderline" if (off or "ununderline" in norm) else "underline"
    # Hyperlinks. Plain "link" only counts with a URL/web/email cue, so "link to the
    # hiring manager" (content) isn't mistaken for a formatting op.
    if ("hyperlink" in low or "clickable" in low or "linkify" in norm
            or ("link" in low and any(k in low for k in (
                "url", "website", "web site", "email", "e-mail", "http", "www")))):
        return "unhyperlink" if (off or "unlink" in norm) else "hyperlink"
    # Bullets.
    if "bullet" in low:
        if off:
            return "unbullet"
        # "add a bullet about X" introduces new CONTENT, not formatting -> defer to LLM.
        if re.search(r"\badd\b", low):
            return ""
        return "bullet"
    return ""


# Résumé section names, to recognize a heading even when the document uses a
# standalone **BOLD** line as the heading (no '## ') -- common in uploaded résumés,
# where a Markdown renderer promotes a short bold line to a heading.
_SECTION_WORDS = {
    "summary", "profile", "objective", "about", "experience", "employment", "work",
    "history", "education", "skills", "expertise", "competencies", "projects",
    "certifications", "certification", "licenses", "awards", "honors", "publications",
    "languages", "interests", "volunteer", "references", "contact",
}


def _is_section_heading(line: str) -> tuple[bool, str]:
    """Whether a line is a top-level SECTION heading (left untouched when editing a
    section's content), and its name. True for Markdown '#'/'##' lines and for a short
    standalone **BOLD** line naming a known résumé section (so docs using '**EDUCATION**'
    localize correctly). A deeper '###'+ line is an ENTRY sub-heading (a job/degree
    title) and a long bold line is content -- NOT section headings -- so a content
    formatting op (e.g. unbold) can still act on them."""
    s = line.strip()
    if s.startswith("#"):
        level = len(s) - len(s.lstrip("#"))
        return level <= 2, s.lstrip("#").strip()
    m = re.fullmatch(r"\*\*(.+?)\*\*", s)
    if m:
        name = m.group(1).strip()
        words = [w.strip(":,.") for w in name.lower().split()]
        if 1 <= len(words) <= 3 and any(w in _SECTION_WORDS for w in words):
            return True, name
    return False, ""


def _doc_sections(lines: list[str]) -> dict[str, tuple[int, int, int]]:
    """Map a lower-cased section name -> (heading_index, content_start, content_end) for
    each section heading in the document (Markdown '## Heading' or a standalone
    **BOLD** section line)."""
    heads = []
    for i, ln in enumerate(lines):
        is_head, name = _is_section_heading(ln)
        if is_head and name:
            heads.append((i, name))
    out: dict[str, tuple[int, int, int]] = {}
    for n, (i, name) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        out[name.lower()] = (i, i + 1, end)
    return out


def _apply_format(line: str, intent: str) -> str:
    """Apply a single formatting op to one Markdown line."""
    if intent == "unbold":
        # Demote an entry sub-heading ('### Title' -> 'Title') so it renders at normal
        # weight instead of a bold heading, and strip any inline **bold**.
        s = re.sub(r"^(\s*)#{1,6}\s+", r"\1", line)
        return re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    if intent == "bold":
        prefix, body = _split_prefix(line)
        if not body or "**" in body:  # empty or already bold -> leave as-is
            return line
        return f"{prefix}**{body}**"
    if intent == "italic":
        prefix, body = _split_prefix(line)
        if not body:
            return line
        # Already emphasized (a single-* pair that isn't part of **bold**) -> leave as-is.
        if "*" in re.sub(r"\*\*(.+?)\*\*", "", body):
            return line
        return f"{prefix}*{body}*"
    if intent == "unitalic":
        # Strip single-* emphasis while protecting the ** bold ** markers.
        protected = re.sub(r"\*\*(.+?)\*\*", lambda m: "\x00" + m.group(1) + "\x00", line)
        protected = re.sub(r"\*(.+?)\*", r"\1", protected)
        return protected.replace("\x00", "**")
    if intent == "underline":
        prefix, body = _split_prefix(line)
        if not body or "<u>" in body.lower():  # empty or already underlined
            return line
        return f"{prefix}<u>{body}</u>"
    if intent == "ununderline":
        return re.sub(r"</?u>", "", line, flags=re.I)
    if intent == "hyperlink":
        return _auto_link(line)
    if intent == "unhyperlink":
        # [text](url) -> text, and <a href=...>text</a> -> text.
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        return re.sub(r"<a\b[^>]*>(.*?)</a>", r"\1", s, flags=re.I)
    if intent == "bullet":
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or _BULLET_RE.match(line):
            return line  # blank, a heading, or already a bullet -> leave as-is
        indent = line[: len(line) - len(stripped)]
        return f"{indent}- {stripped.rstrip()}"
    if intent == "unbullet":
        return _BULLET_RE.sub(r"\1", line)
    return line


def format_edits(text: str, instruction: str) -> Optional[list[dict]]:
    """Deterministic edits for a pure-formatting instruction (bold/unbold/bullets).

    Returns a list of reword edits (possibly empty when there is nothing to change),
    or ``None`` when the instruction is not a recognized formatting op — in which case
    the caller falls back to the LLM. Only acts when it can localize the change to a
    named section (or the instruction targets the whole document), so it never guesses
    at which lines to touch."""
    text = text or ""
    intent = _format_intent(instruction or "")
    if not intent:
        return None
    lines = text.split("\n")
    low = (instruction or "").lower()
    # Whether the instruction targets the section HEADING itself ("bold the section
    # header word 'Education'", "bold the Education heading/title") rather than the
    # section's content. Without this, a formatting op localizes to the section and
    # (because heading lines are skipped) lands on the body lines -- e.g. bolding the
    # degree lines when the user asked to bold the "Education" heading.
    heading_cue = any(
        p in low for p in ("heading", "header", "title", "the word", "this word", "section name")
    )
    sections = _doc_sections(lines)
    targets: list[int] = []
    heading_targets: list[int] = []
    label = ""
    for name, (h, cstart, cend) in sections.items():
        if any(w in low for w in name.split() if len(w) > 2):
            label = name
            heading_targets.append(h)
            targets.extend(range(cstart, cend))
    # An explicit heading command acts on the heading line ONLY (never the body).
    if heading_cue and heading_targets:
        targets = heading_targets
    if not targets:
        # Hyperlinking is non-destructive (only lines that actually contain a bare
        # URL/email change), so default it to the whole document — contact links
        # usually sit in the header, above any section heading.
        if _FMT_ALL.search(instruction or "") or intent in ("hyperlink", "unhyperlink"):
            targets = list(range(len(lines)))
        else:
            return None  # can't localize safely -> defer to the LLM
    edits: list[dict] = []
    seen: set[str] = set()
    for idx in targets:
        orig = lines[idx]
        # Leave section-heading lines alone (both '## X' and standalone **SECTION**),
        # so a CONTENT-formatting op never strips a heading's own styling. An explicit
        # heading command (heading_cue) is the exception: it is meant to act on the
        # heading line.
        if not orig.strip() or orig in seen or (_is_section_heading(orig)[0] and not heading_cue):
            continue
        new = _apply_format(orig, intent)
        if new != orig:
            seen.add(orig)
            edits.append({
                "action": "reword",
                "section": label.title(),
                "before": orig,
                "after": new,
                "rationale": f"{intent} formatting",
            })
    return edits


# -- smart bullet matching (replace vs add) ---------------------------------
# Deterministic: decide whether a new bullet is a stronger version of an existing
# résumé bullet (-> offer REPLACE) or genuinely new (-> ADD), by topic-term overlap.
# No LLM, so it is instant and reliable.
_BULLET_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "for", "with", "by", "on", "at",
    "as", "is", "are", "was", "were", "be", "been", "being", "that", "this", "these",
    "those", "from", "into", "over", "under", "per", "up", "down", "out", "via", "plus",
    "their", "its", "it", "i", "you", "your", "our", "we", "they", "them", "his", "her",
    "also", "across", "while", "than", "then", "so", "including", "etc",
}
_TERM_RE = re.compile(r"[a-z0-9]+")
_RES_BULLET_RE = re.compile(r"^(\s*)[-*•‣●]\s+(.*)$")


def _strip_inline_md(s: str) -> str:
    """Drop bullet markers and inline **bold** / *italic* / [text](url) so two bullets
    compare (and display) as plain text."""
    s = _RES_BULLET_RE.sub(r"\2", s or "").strip()
    s = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    return s.strip()


def _bullet_terms(text: str) -> tuple[frozenset, frozenset]:
    """A bullet's significant word terms and numeric tokens. Stopwords and very short
    tokens are dropped; a light plural-stem folds 'users'/'user' together."""
    words: set[str] = set()
    nums: set[str] = set()
    for t in _TERM_RE.findall((text or "").lower()):
        if any(c.isdigit() for c in t):
            nums.add(t)
        if len(t) <= 2 or t in _BULLET_STOP:
            continue
        words.add(t[:-1] if len(t) > 4 and t.endswith("s") else t)
    return frozenset(words), frozenset(nums)


def _overlap_score(a: tuple[frozenset, frozenset], b: tuple[frozenset, frozenset]) -> float:
    """Topic-overlap in [0,1]: the share of the SMALLER bullet's significant terms also in
    the other (so a concise new bullet still matches a longer existing one), plus a small
    boost for shared metrics like '287' (a strong same-accomplishment signal)."""
    aw, an = a
    bw, bn = b
    if not aw or not bw:
        return 0.0
    coeff = len(aw & bw) / min(len(aw), len(bw))
    boost = min(0.25, 0.12 * len(an & bn))
    return round(min(1.0, coeff + boost), 3)


def extract_resume_bullets(text: str) -> list[dict]:
    """Every bullet line in the résumé markdown as {"line": exact raw line, "text": plain
    body}. ``line`` is the verbatim document text (a reword edit's ``before``); ``text`` is
    marker/markdown-stripped for display and matching."""
    out: list[dict] = []
    for ln in (text or "").split("\n"):
        if not _RES_BULLET_RE.match(ln):
            continue
        plain = _strip_inline_md(ln)
        if plain:
            out.append({"line": ln.rstrip(), "text": plain})
    return out


def match_bullets(
    candidates: list[str],
    targets: list[dict],
    *,
    threshold: float = 0.5,
    top_k: int = 3,
) -> list[dict]:
    """For each candidate bullet, rank ``targets`` (each {"line","text"}) by topic overlap
    and recommend REPLACE the best-matching existing bullet when the top score clears
    ``threshold``, else ADD (it reads as new). Returns per candidate:
    {candidate, recommend, best_score, replace: {line,text,score}|None,
     alternatives: [{line,text,score}, ...]}."""
    scored = [(t, _bullet_terms(t.get("text", ""))) for t in targets if t.get("text")]
    out: list[dict] = []
    for c in candidates:
        ct = _bullet_terms(_strip_inline_md(c))
        ranked = sorted(
            ((_overlap_score(ct, tt), t) for t, tt in scored),
            key=lambda x: x[0], reverse=True,
        )
        ranked = [(s, t) for s, t in ranked if s > 0][:top_k]
        best = ranked[0] if ranked else None
        is_replace = bool(best) and best[0] >= threshold
        out.append({
            "candidate": c,
            "recommend": "replace" if is_replace else "add",
            "best_score": best[0] if best else 0.0,
            "replace": ({"line": best[1]["line"], "text": best[1]["text"], "score": best[0]}
                        if is_replace else None),
            "alternatives": [
                {"line": t["line"], "text": t["text"], "score": s} for s, t in ranked
            ],
        })
    return out


class ResumeAssistant:
    def __init__(
        self, llm: Optional[LLMProvider] = None, *, premium_llm: Optional[LLMProvider] = None
    ) -> None:
        #: ``llm`` = the critique/summary/parse tier (cheap by default — review,
        #: change summaries, structured parse, template styling, qualifications).
        self.llm = llm or build_llm()
        #: The configured premium provider, or ``None`` when the premium tier is
        #: disabled (then :pyattr:`premium` transparently uses ``self.llm``).
        self._premium = premium_llm

    @property
    def premium(self) -> LLMProvider:
        """The high-value generative tier (bullet generation, evidence analysis/
        synthesis, résumé/cover rewrites). Resolves live to ``self.llm`` when no
        premium provider is configured, so (a) behaviour is unchanged until premium is
        set and (b) reassigning ``self.llm`` (e.g. in tests) still drives it."""
        return self._premium or self.llm

    # -- review -------------------------------------------------------------
    def review(
        self, resume: Resume, *, job: Optional[JobPosting] = None, narrative: bool = True
    ) -> ResumeReview:
        text = (resume.rendered_text or "").strip()
        words = _WORD_RE.findall(text)
        wc = len(words)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        bullets = [ln for ln in lines if re.match(r"^[-*•\d.]", ln)]
        quantified = [ln for ln in bullets if _METRIC_RE.search(ln)]
        lower = text.lower()
        weak_hits = [w for w in _WEAK if w in lower]
        has_action = any(v in lower for v in _STRONG_HINT)

        # Missing requirements, matched on their salient skill keywords — a raw requirement is
        # often a whole sentence that never substring-matches a résumé, which produced noisy,
        # non-actionable "missing" items and dragged the keyword score. See ats.requirement_coverage.
        # When the posting has no usable parsed requirements, fall back to skills mined from its
        # description, so keyword-gap analysis still works instead of silently doing nothing.
        missing_keywords: list[str] = []
        scored_requirements: list[str] = []
        if job:
            from jobsearch.engines.generation.ats import (
                effective_requirements,
                requirement_coverage,
            )

            scored_requirements = effective_requirements(
                job.requirements or [], getattr(job, "description", "") or ""
            )
            if scored_requirements:
                _, missing_keywords = requirement_coverage(text, scored_requirements)

        suggestions: list[ResumeSuggestion] = []
        strengths: list[str] = []

        if wc == 0:
            return ResumeReview(
                resume_id=resume.id,
                summary="No readable résumé text yet — upload or generate one first.",
            )

        # Quantified impact — the XYZ formula (did X, measured by Y, via Z).
        if bullets and len(quantified) / max(1, len(bullets)) < 0.4:
            suggestions.append(ResumeSuggestion(
                category="impact", severity="important",
                title="Quantify impact with the XYZ formula",
                detail="Fewer than half your bullets have numbers. Rewrite them as "
                       "'Accomplished [X] measured by [Y] by doing [Z]' -- add %, $, "
                       "counts, or time saved so results are concrete, not duties.",
            ))
        elif quantified:
            strengths.append("Uses concrete metrics to show impact.")

        # Weak verbs
        if weak_hits:
            suggestions.append(ResumeSuggestion(
                category="impact", severity="important",
                title="Swap generic phrases for strong action verbs",
                detail="Phrases like " + ", ".join(sorted(weak_hits)[:3]) +
                       " read as duties. Lead bullets with verbs like led, built, drove.",
            ))
        elif has_action:
            strengths.append("Leads with strong action verbs.")

        # Length
        if wc < 200:
            suggestions.append(ResumeSuggestion(
                category="length", severity="suggestion",
                title="Add more substance",
                detail=f"At ~{wc} words this is quite short. Expand on scope, "
                       "responsibilities, and outcomes.",
            ))
        elif wc > 900:
            suggestions.append(ResumeSuggestion(
                category="length", severity="suggestion",
                title="Tighten for length",
                detail=f"At ~{wc} words it's long. Trim to the most relevant, "
                       "high-impact points (aim for 1-2 pages).",
            ))
        else:
            strengths.append("Well-judged length.")

        # Keyword coverage vs the job
        if missing_keywords:
            suggestions.append(ResumeSuggestion(
                category="keywords", severity="critical" if len(missing_keywords) > 3 else "important",
                title="Cover the job's key requirements",
                detail="This role emphasises " + ", ".join(missing_keywords[:6]) +
                       ". If you have that experience, surface it explicitly (ATS scans for it).",
            ))
        elif scored_requirements:
            strengths.append("Covers the target role's key requirements.")

        # Structure
        if not bullets:
            suggestions.append(ResumeSuggestion(
                category="structure", severity="suggestion",
                title="Use bullet points",
                detail="Break dense paragraphs into bullets -- easier to scan for "
                       "both recruiters and ATS.",
            ))

        # ATS parseability -- layout that trips single-column parsers.
        ats_flags = _ats_flags(text, lines)
        if ats_flags:
            suggestions.append(ResumeSuggestion(
                category="ats", severity="important",
                title="Fix ATS-unfriendly formatting",
                detail="Detected " + "; ".join(ats_flags) + ". Use a single column with "
                       "standard headings so applicant tracking systems parse it cleanly.",
            ))

        # Completeness -- the sections recruiters and parsers expect.
        missing_sections = _missing_sections(text)
        if missing_sections:
            suggestions.append(ResumeSuggestion(
                category="sections", severity="important" if "contact info" in missing_sections else "suggestion",
                title="Add the expected sections",
                detail="Missing or unlabeled: " + ", ".join(missing_sections) + ". ATS parsers "
                       "look for clear Experience, Education, Skills, and contact details.",
            ))

        # First-person pronouns -- resumes read in implied first person.
        if _PRONOUN_RE.search(text):
            suggestions.append(ResumeSuggestion(
                category="clarity", severity="suggestion",
                title="Drop first-person pronouns",
                detail="Remove 'I', 'my', and 'me'; open each line with a strong action "
                       "verb instead (recruiters expect the implied first person).",
            ))

        score = 100
        score -= 18 if (bullets and len(quantified) / max(1, len(bullets)) < 0.4) else 0
        score -= 12 if weak_hits else 0
        score -= min(20, 5 * len(missing_keywords))
        score -= 10 if (wc < 200 or wc > 900) else 0
        score -= 8 if not bullets else 0
        score = max(0, min(100, score))

        # The narrative (one-paragraph assessment + content summary) is the only
        # part that needs the LLM. Skip it for a cheap score/grade (e.g. list cards).
        summary = self._summary(resume, job, score, strengths, suggestions) if narrative else ""
        content_summary = self._content_summary(resume) if narrative else ""
        ratings = self._ratings(bullets, quantified, weak_hits, has_action, wc, job,
                                missing_keywords, ats_flags, missing_sections)
        return ResumeReview(
            resume_id=resume.id,
            score=score,
            grade=_grade(score),
            summary=summary,
            content_summary=content_summary,
            ratings=ratings,
            strengths=strengths,
            suggestions=sorted(
                suggestions,
                key=lambda s: {"critical": 0, "important": 1, "suggestion": 2}[s.severity],
            ),
            missing_keywords=missing_keywords,
            word_count=wc,
        )

    def _ratings(
        self, bullets, quantified, weak_hits, has_action, wc, job, missing_keywords,
        ats_flags=(), missing_sections=(),
    ) -> list[QualityRating]:
        """Rate the résumé against the standards recruiters actually screen on —
        a transparent breakdown behind the single overall score."""
        ratings: list[QualityRating] = []

        # Impact & results — bullets carrying concrete metrics.
        if bullets:
            ratio = len(quantified) / max(1, len(bullets))
            s = 45 + 55 * min(1.0, ratio / 0.5)
            note = f"{len(quantified)} of {len(bullets)} bullets quantify results."
        else:
            s, note = 55, "No bullet points to measure quantified impact."
        ratings.append(_rating("Impact & results", s, note))

        # Action language — strong verbs vs passive duty phrasing.
        if has_action and not weak_hits:
            s, note = 95, "Leads with strong action verbs."
        elif has_action and weak_hits:
            s, note = 72, "Strong verbs mixed with some passive phrasing."
        elif weak_hits:
            s, note = 48, "Relies on passive phrases like 'responsible for'."
        else:
            s, note = 62, "Few explicit action verbs."
        ratings.append(_rating("Action language", s, note))

        # Keywords / ATS — coverage of a target role's requirements when given.
        if job and job.requirements:
            total = len(job.requirements)
            covered = total - len(missing_keywords)
            s = 100 * covered / max(1, total)
            note = f"Covers {covered} of {total} target-role requirements."
        else:
            s, note = 75, "Add a target job to score ATS keyword coverage precisely."
        ratings.append(_rating("Keywords / ATS", s, note))

        # Structure & scannability.
        if bullets:
            s, note = 90, "Uses scannable bullet points."
        else:
            s, note = 55, "Dense paragraphs; bullets would scan better."
        ratings.append(_rating("Structure", s, note))

        # Length — ~200-900 words (roughly 1-2 pages).
        if 200 <= wc <= 900:
            s, note = 95, f"~{wc} words: well-judged length."
        elif 120 <= wc < 200 or 900 < wc <= 1200:
            s = 70
            note = f"~{wc} words: a little {'short' if wc < 200 else 'long'}."
        else:
            s = 50
            note = f"~{wc} words: {'too short' if wc < 200 else 'too long'} for a strong resume."
        ratings.append(_rating("Length", s, note))

        # ATS parseability -- single-column, parser-safe layout.
        if ats_flags:
            s = max(35, 90 - 20 * len(ats_flags))
            note = "Parser risk: " + "; ".join(list(ats_flags)[:2]) + "."
        else:
            s, note = 92, "Clean, single-column layout parses well."
        ratings.append(_rating("ATS parseability", s, note))

        # Completeness -- the expected sections are present and labeled.
        expected = 4  # experience, education, skills, contact info
        present = expected - len(missing_sections)
        s = round(100 * max(0, present) / expected)
        note = (f"Missing: {', '.join(list(missing_sections)[:4])}." if missing_sections
                else "All expected sections present.")
        ratings.append(_rating("Completeness", s, note))
        return ratings

    def _content_summary(self, resume: Resume) -> str:
        """A factual summary of WHAT the résumé says (candidate profile) — distinct
        from the quality assessment. LLM when available, deterministic fallback."""
        text = (resume.rendered_text or "").strip()
        if not text:
            return ""
        try:
            out = self.llm.complete(
                f"Résumé:\n{text[:3000]}\n\nIn 2-3 sentences, summarize WHAT this résumé says "
                "about the candidate: seniority, industries/domains, core skills, and one or two "
                "notable achievements. Summarize only; do not evaluate or give advice.",
                system="You summarize résumés factually and concisely.",
                max_tokens=170,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001 - never break review on LLM error
            pass
        skills = extract_skills(text, limit=8)
        parts = []
        if resume.target_role:
            parts.append(f"Candidate targeting {resume.target_role} roles.")
        if skills:
            parts.append("Core skills: " + ", ".join(skills) + ".")
        return " ".join(parts) or "Resume covering the candidate's professional experience and skills."

    def _summary(self, resume, job, score, strengths, suggestions) -> str:
        """A one-paragraph expert assessment. Uses the LLM (expert reviewer persona +
        rubric) when available, else a deterministic fallback so review never depends
        on the network."""
        try:
            prompt = (
                f"Resume (excerpt):\n{(resume.rendered_text or '')[:2800]}\n\n"
                f"Target role: {job.title if job else 'general'}\n"
                f"Rubric score: {score}/100. Detected issues: "
                + ("; ".join(f"{s.title} ({s.detail})" for s in suggestions[:4]) or "none")
                + "\n\nWrite a candid one-paragraph assessment (4-6 sentences). Lead with the "
                "single highest-leverage fix, ground each point in the rubric (quantified "
                "impact / action verbs / ATS parseability / keyword fit / structure / length), "
                "and reference specifics from the resume. No generic praise."
            )
            out = self.llm.complete(prompt, system=_EXPERT_REVIEWER, max_tokens=260).strip()
            if out:
                return soften_tone(out)
        except Exception:  # noqa: BLE001 - never break review on LLM error
            pass
        top = suggestions[0].title.lower() if suggestions else "a few small refinements"
        return (
            f"This resume scores {score}/100. "
            + (f"Strengths: {strengths[0].lower()} " if strengths else "")
            + (f"The biggest opportunity is to {top}." if suggestions else "It's in good shape.")
        )

    def qualifications(
        self, resume: Resume, job: JobPosting, *,
        fit_score: int, matching_skills: list[str], gap_skills: list[str],
    ) -> str:
        """A short perspective on how the candidate qualifies for THIS specific job —
        grounded in the résumé and the job's requirements. LLM when available, with a
        deterministic fallback so it never depends on the network."""
        text = (resume.rendered_text or "").strip()
        if not text:
            return ""
        try:
            out = self.premium.complete(
                f"Job: {job.title} at {job.company}\n"
                f"Job requirements: {', '.join(job.requirements[:12]) or 'n/a'}\n"
                f"Resume (excerpt):\n{text[:2500]}\n\n"
                f"Fit score: {fit_score}/100. Already covers: {', '.join(matching_skills[:8]) or 'n/a'}. "
                f"Gaps: {', '.join(gap_skills[:8]) or 'none'}.\n"
                "In 3-4 sentences, give a candid perspective on how well this candidate qualifies "
                "for THIS role: their most relevant, evidence-backed strengths and the specific "
                "gaps versus the requirements. Cite specifics; do not restate the score.",
                system=_EXPERT_REVIEWER,
                max_tokens=220,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001 - never break on the LLM
            pass
        strong = ", ".join(matching_skills[:4])
        gaps = ", ".join(gap_skills[:4])
        parts = [f"You look like a {fit_score}/100 fit for {job.title} at {job.company}."]
        if strong:
            parts.append(f"Your background already covers {strong}.")
        if gaps:
            parts.append(f"The role also emphasises {gaps}, which your resume does not surface yet.")
        return " ".join(parts)

    # -- revise -------------------------------------------------------------
    def revise(
        self, resume: Resume, instruction: str, *, job: Optional[JobPosting] = None,
        known_skills: Optional[list[str]] = None,
    ) -> ResumeRevision:
        """Prompt-controlled rewrite. ``known_skills`` are skills the candidate has CONFIRMED they
        hold (profile + résumé-mined + attested) — the rewrite may truthfully surface any the role
        calls for, but never invent one beyond that list or the résumé. This lets a genuinely
        qualified candidate's skills show up (and count toward ATS) without fabrication."""
        instruction = (instruction or "").strip()
        base = (resume.rendered_text or "").strip()
        known_skills = [s for s in (known_skills or []) if (s or "").strip()]
        if not instruction:
            raise ValueError("an instruction is required (e.g. 'make it more concise')")
        if not base:
            raise ValueError("this résumé has no text to revise")
        # Skills the ROLE requires that the candidate has CONFIRMED they hold: the rewrite should
        # ensure the Skills section lists these (honest — the user confirmed them; and it's exactly
        # what ATS scans). Without this explicit direction the model stays conservative and leaves a
        # genuinely-qualified candidate's skills off, so tailoring shows no improvement.
        must_list = _role_relevant_confirmed(job, known_skills) if job else []
        prompt = (
            f"Instruction: {instruction}\n"
            + (f"Target role: {job.title} at {job.company}\n" if job else "")
            + (f"\nConfirmed skills the candidate holds — surface any the role calls for, phrased "
               f"truthfully, but never add a skill beyond this list or the résumé: "
               f"{', '.join(known_skills)}\n" if known_skills else "")
            + (f"\nThe role requires these skills, which the candidate has CONFIRMED they hold — "
               f"ensure the Skills section lists each one (they are genuine). Do NOT fabricate "
               f"experience bullets or metrics for them; listing them under Skills is enough: "
               f"{', '.join(must_list)}\n" if must_list else "")
            + f"\nCurrent resume:\n{base[:6000]}\n\nRewrite it accordingly."
        )
        try:
            preview = self.premium.complete(
                prompt, system=_revise_system(known_skills), max_tokens=1200
            ).strip()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("revision service is unavailable right now") from exc
        preview = preview or base
        # Deterministic backstop: guarantee the confirmed-and-required skills are actually present
        # (the model follows the directive only ~2/3 of the time), so a qualified candidate's ATS
        # coverage is reliable, not a coin flip. Honest — every injected skill was confirmed.
        preview = _ensure_skills_listed(preview, must_list)

        # Honesty guardrail (structural, not just the prompt): flag any impact figures the
        # rewrite introduced that weren't in the original, so the user verifies them.
        warnings: list[str] = []
        introduced = _introduced_figures(base, preview)
        if introduced:
            warnings.append(
                "This rewrite introduces figures that weren't in your original: "
                + ", ".join(introduced[:8])
                + ". Verify each is accurate — don't keep any you can't support."
            )
        # …and any skills it surfaced that are neither in the original nor confirmed by the user.
        surfaced = _unbacked_skills(base, preview, known_skills)
        if surfaced:
            warnings.append(
                "This rewrite adds skills not in your original or your confirmed list: "
                + ", ".join(surfaced[:8])
                + ". Only keep ones you genuinely have — confirm them first."
            )

        # Before→after keyword-coverage delta vs the target job, so the user sees whether the
        # tailoring actually improved ATS fit (and which requirements it now surfaces).
        ats_before = ats_after = ats_delta = None
        newly_covered: list[str] = []
        if job:
            from jobsearch.engines.generation.ats import (
                effective_requirements,
                requirement_coverage,
            )

            reqs = effective_requirements(job.requirements or [], getattr(job, "description", "") or "")
            if reqs:
                ats_before, miss_before = requirement_coverage(base, reqs)
                ats_after, miss_after = requirement_coverage(preview, reqs)
                ats_delta = round(ats_after - ats_before, 1)
                still_missing = {m.lower() for m in miss_after}
                newly_covered = [k for k in miss_before if k.lower() not in still_missing]

        return ResumeRevision(
            resume_id=resume.id, instruction=instruction, preview=preview,
            warnings=warnings, ats_before=ats_before, ats_after=ats_after,
            ats_delta=ats_delta, newly_covered=newly_covered,
        )

    # -- span-level rephrase (a word / sentence / paragraph) ---------------
    def rephrase(
        self, text: str, *, instruction: str = "", mode: str = "", context: str = "",
        tone: str = "", count: int = 3,
    ) -> list[str]:
        """Return up to ``count`` alternative phrasings of a selected span -- a word,
        sentence, or paragraph the user highlighted in a document.

        Rephrases ONLY: preserves the original meaning and never invents facts,
        metrics, employers, or skills. ``instruction`` steers it ("more concise",
        "stronger verb", "warmer"); ``mode`` (word|sentence|paragraph) and
        ``context`` (surrounding text) sharpen the result. LLM with a deterministic
        fallback so it always returns at least the original."""
        span = (text or "").strip()
        if not span:
            return []
        count = max(1, min(int(count or 3), 6))
        mode = (mode or "").strip().lower()
        want = {
            "word": f"{count} stronger or clearer single-word (or very short) alternatives",
            "sentence": f"{count} alternative phrasings of this sentence",
            "paragraph": f"{count} alternative phrasings of this paragraph",
        }.get(mode, f"{count} alternative phrasings")
        style = f" Aim for a {tone} tone." if tone.strip() else ""
        steer = f" Follow this instruction: {instruction.strip()}." if instruction.strip() else ""
        ctx = f"\nSurrounding text (for context, do not rephrase it):\n{context.strip()[:1200]}" if context.strip() else ""
        try:
            out = self.premium.complete(
                f"Rephrase the SELECTED text below. Return ONLY a JSON array of {want} "
                "as strings, best first. Preserve the original meaning and keep it truthful -- "
                "never add facts, numbers, employers, titles, or skills that are not already "
                "present." + steer + style +
                f"\n\nSELECTED text:\n{span[:1500]}" + ctx,
                system="You are a precise editor. You rephrase a selected span without changing "
                       "its meaning or inventing anything, and output only a JSON array of strings.",
                max_tokens=500,
            )
            data = json.loads(_extract_json(out))
            if isinstance(data, list):
                opts = [str(o).strip() for o in data if str(o).strip()]
                # De-dupe (case-insensitive) and drop an option identical to the input.
                seen, uniq = set(), []
                for o in opts:
                    k = o.lower()
                    if k in seen or k == span.lower():
                        continue
                    seen.add(k)
                    uniq.append(o)
                if uniq:
                    return uniq[:count]
        except Exception:  # noqa: BLE001 - fall back to a deterministic suggestion
            pass
        # Deterministic fallback: for a known weak word, offer its stronger verbs;
        # otherwise echo the original so the caller always has something to show.
        low = span.lower().strip(".,;:")
        for weak, alts in _WEAK_ALTS.items():
            if low == weak:
                return alts[:count]
        return [span]

    def compose_bullets_intent(self, instruction: str) -> dict:
        """Classify what an Ask-AI instruction actually wants, so a NON-bullet ask isn't
        force-fit into a composed bullet. Returns ``{kind, section}`` where ``kind`` is
        ``compose`` (draft a bullet — the default), ``revert`` (restore/undo prior wording),
        or ``remove`` (delete something). ``section`` is the target the user named, if any
        ("restore the wording under IT Leader …" -> "IT Leader"). Deterministic."""
        text = (instruction or "").strip()
        low = text.lower()
        kind = "compose"
        if re.search(r"\b(restore|revert|undo|roll\s*back|put\s+(it\s+)?back|"
                     r"change(?:d)?\s+(?:it\s+)?back|go\s+back|set\s+(?:it\s+)?back|"
                     r"previous\s+wording|original\s+wording|back\s+to\s+(?:the\s+)?"
                     r"(?:previous|original|old))\b", low):
            kind = "revert"
        elif re.search(r"\b(remove|delete|take\s+out|get\s+rid\s+of|strike\s+out)\b", low):
            kind = "remove"
        section = ""
        m = re.search(r"\b(?:under|in|for|to|from)\s+(?:the\s+)?"
                      r"([A-Za-z][\w&/ ]{1,40}?)"
                      r"(?=\s+(?:section|heading|statement|to|back|and|again)\b|[,.]|$)", text)
        if m:
            section = m.group(1).strip(" .,:-")
        return {"kind": kind, "section": section}

    def compose_bullets(
        self, resume: Resume, *, instruction: str = "", raw: str = "",
        job=None, role: str = "", count: int = 3, exclude: Optional[list[str]] = None,
    ) -> list[dict]:
        """Draft candidate résumé bullets from a plain-language ask and/or rough notes, for the
        user to pick from and edit.

        Two kinds of input (either or both): ``instruction`` is the plain request ("add a bullet
        that shows my work at the forefront of AI implementation at scale"); ``raw`` is rough idea
        text to polish and expand. Returns up to ``count`` option dicts:
        ``{text, claims, rationale, needs_attestation, unverified_claims}`` — best first.

        ``exclude`` lists bullets/ideas the user has ALREADY added or dismissed this editing
        session; they are never re-proposed (nor are the résumé's own existing bullets), so making
        a new adjustment never reintroduces an earlier change and the user needn't repeat the list.

        Honest by construction: never fabricates a specific metric, employer, tool, or title (uses a
        ``[bracketed placeholder]`` where a number would strengthen the line), and marks
        ``needs_attestation`` when an option asserts something the résumé doesn't already evidence,
        so the caller can ask the user to confirm it's true before inserting."""
        instruction, raw = (instruction or "").strip(), (raw or "").strip()
        if not instruction and not raw:
            return []
        count = max(1, min(int(count or 3), 6))
        resume_text = (resume.rendered_text or "").strip()
        low_resume = resume_text.lower()
        exclude = [e.strip() for e in (exclude or []) if (e or "").strip()]

        # Block re-proposing anything already handled this session, or any bullet already on the
        # résumé, so an adjustment can't resurrect an earlier change (normalized, fuzzy).
        def _norm(s: str) -> str:
            return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", (s or "").lower())).strip()

        blocked = {_norm(e) for e in exclude}
        # In pure "add a new bullet" mode, also avoid restating a bullet the résumé already has.
        # NOT in polish mode (raw given) — there the user is deliberately expanding an existing
        # line, so an overlap with it is the point, not a duplicate to suppress.
        if not raw:
            for _bl in extract_resume_bullets(resume_text):
                blocked.add(_norm(_bl["text"]))
        blocked.discard("")

        def _is_blocked(text: str) -> bool:
            import difflib
            nt = _norm(text)
            if not nt:
                return True
            for b in blocked:
                if not b:
                    continue
                if nt == b:
                    return True
                # Containment only when BOTH are substantial, so a tiny token (e.g. a 1-word
                # résumé bullet) can't match everything via substring.
                if len(b) >= 12 and len(nt) >= 12 and (nt in b or b in nt):
                    return True
                if difflib.SequenceMatcher(None, nt, b).ratio() >= 0.85:
                    return True
            return False

        target = ""
        if job is not None:
            target = f"\nTarget role: {getattr(job, 'title', '')} at {getattr(job, 'company', '')}. Mirror its language only where truthful."
        elif role.strip():
            target = f"\nTarget role: {role.strip()}."
        ask = ""
        if instruction:
            ask += f"\nUser's request: {instruction}"
        if raw:
            ask += f"\nRough bullet idea(s) to polish and expand:\n{raw[:1500]}"
        if exclude:
            handled = "\n".join(f"- {e}" for e in exclude[:20])
            ask += ("\n\nALREADY handled this session — do NOT propose, repeat, or restate any of "
                    f"these (or close rewordings); draft only NEW bullets for the current request:\n{handled}")

        try:
            out = self.premium.complete(
                f"Draft {count} candidate résumé bullet points for the user to choose from, best "
                "first. Each must be ONE line, start with a strong past-tense action verb, be "
                "concise and achievement-oriented, and directly reflect ONLY the user's current "
                "request. The request may be phrased as a META-instruction describing what a "
                "bullet should contain (e.g. \"one of the bullets should mention X\", \"make sure "
                "a bullet covers Y\") — extract the actual SUBJECT MATTER and write the bullet "
                "about it; NEVER echo the framing itself (never output words like \"one of the "
                "bullets\", \"should mention\", \"make sure\", \"I want a bullet\"). Where a "
                "metric would strengthen it, use a [bracketed placeholder] such as [X]% or [N] — "
                "NEVER invent a specific number, employer, tool, client, or title that isn't given. "
                'Return ONLY a JSON array of objects: {"text": str, "claims": [str], "rationale": '
                "str}, where `claims` lists the skills or accomplishments the bullet asserts."
                + target +
                f"\n\nThe user's current résumé (for grounding — don't contradict or restate it):\n{resume_text[:2500]}"
                + ask,
                system="You are an expert résumé writer. You draft strong, truthful bullet options "
                       "for the CURRENT request only, never re-proposing bullets already on the "
                       "résumé or already handled, and never fabricating specific facts or numbers; "
                       "output only a JSON array.",
                max_tokens=700,
            )
            data = json.loads(_extract_json_array(out))
            cands: list[dict] = []
            seen: set[str] = set()
            for item in (data if isinstance(data, list) else []):
                if isinstance(item, str):
                    item = {"text": item, "claims": [], "rationale": ""}
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text", "")).strip().lstrip("-*•").strip()
                if not text or text.lower() in seen or _is_blocked(text):
                    continue
                seen.add(text.lower())
                claims = [str(c).strip() for c in (item.get("claims") or []) if str(c).strip()][:6]
                # A claim the résumé doesn't already evidence needs the user's attestation.
                unverified = [c for c in claims if c.lower() not in low_resume]
                # A from-scratch ask (instruction, no raw facts) always asks the user to confirm.
                needs = bool(unverified) or (bool(instruction) and not raw)
                cands.append({
                    "text": text, "claims": claims,
                    "rationale": str(item.get("rationale", "")).strip(),
                    "needs_attestation": needs, "unverified_claims": unverified,
                })
                if len(cands) >= count:
                    break
            if cands:
                return cands
        except Exception:  # noqa: BLE001 — deterministic fallback below
            pass

        # Deterministic fallback: shape the input into one editable draft (no LLM). Strip the
        # meta-framing so the draft is ABOUT the subject, not a literal echo of the request
        # ("one of the bullets should mention X" -> "X"), then take the first sentence.
        base = raw or _bullet_subject(instruction)
        base = re.split(r"[.\n]", base)[0].strip().rstrip(".")[:200]
        if not base or _is_blocked(base):
            return []
        draft = base[0].upper() + base[1:]
        return [{
            "text": draft, "claims": [], "rationale": "A starting draft from your input — edit it and add a metric.",
            "needs_attestation": bool(instruction and not raw), "unverified_claims": [],
        }]

    # -- template style generation -----------------------------------------
    def generate_template_style(self, prompt: str) -> ResumeTemplateStyle:
        """Turn a plain-language style description ("clean two-column tech résumé, teal
        accent, modern sans-serif") into a template style config. LLM with a keyword
        fallback so it works offline; always returns a valid, ATS-safe config."""
        prompt = (prompt or "").strip()
        try:
            out = self.llm.complete(
                "Design a resume style config from this description and return ONLY JSON with keys: "
                "accent_color (hex), font_family (sans|serif|mono), layout (single|two-column), "
                "heading_style (underline|bar|plain|caps), density (compact|normal|spacious), "
                "name_size (small|medium|large), uppercase_headings (bool), show_divider (bool). "
                "Keep it clean and ATS-friendly.\n\nDescription: " + prompt[:400],
                system="You design resume templates and output only valid JSON config.",
                max_tokens=250,
            )
            data = json.loads(_extract_json(out))
            return ResumeTemplateStyle.model_validate({k: v for k, v in data.items()
                                                       if k in ResumeTemplateStyle.model_fields})
        except Exception:  # noqa: BLE001 - keyword fallback
            pass
        low = prompt.lower()
        style = ResumeTemplateStyle()
        colors = {"teal": "#0d9488", "green": "#16a34a", "navy": "#1e3a8a", "black": "#111111",
                  "purple": "#7c3aed", "red": "#dc2626", "orange": "#ea580c", "gray": "#374151",
                  "grey": "#374151", "blue": "#2563eb"}
        for name, hexv in colors.items():
            if name in low:
                style.accent_color = hexv
                break
        if "serif" in low:
            style.font_family = "serif"
        if "mono" in low:
            style.font_family = "mono"
        if "two" in low and "column" in low:
            style.layout = "two-column"
        if any(w in low for w in ("minimal", "spacious", "airy")):
            style.density = "spacious"
            style.show_divider = False
        if any(w in low for w in ("compact", "dense")):
            style.density = "compact"
        return style

    # -- structured parse (JSON Resume) ------------------------------------
    def structure(self, resume: Resume) -> ResumeData:
        """Parse a résumé's text into the JSON Resume schema (structured fields), so it
        can be rendered into any template and improved field-by-field. LLM extraction
        with a deterministic fallback; never invents facts."""
        text = (resume.rendered_text or "").strip()
        if not text:
            return ResumeData()
        try:
            out = self.llm.complete(
                "Extract the resume below into JSON Resume format. Return ONLY valid JSON with "
                "keys: basics{name,label,email,phone,url,summary,location{city,region}}, "
                "work[{name,position,startDate,endDate,summary,highlights[]}], "
                "education[{institution,area,studyType,startDate,endDate}], "
                "skills[{name,keywords[]}]. Use empty strings/arrays when unknown. Do NOT invent "
                "anything not in the text.\n\nResume:\n" + text,
                system="You extract structured data from resumes and output only JSON.",
                max_tokens=4000,
            )
            data = json.loads(_extract_json(out))
            parsed = ResumeData.model_validate(data)
            if parsed.basics.name or parsed.work or parsed.skills:
                return parsed
        except Exception:  # noqa: BLE001 - fall back to heuristics
            pass
        # Deterministic fallback: name from the first line, skills mined, summary.
        lines = [ln.strip().lstrip("#* ").strip() for ln in text.splitlines() if ln.strip()]
        name = lines[0] if lines else ""
        if len(name) > 60 or "@" in name:  # first line wasn't a name
            name = ""
        skills = extract_skills(text, limit=20)
        return ResumeData(
            basics=ResumeBasics(name=name, label=resume.target_role, summary=text[:500]),
            skills=[ResumeSkill(name=s) for s in skills],
        )

    def strengthen(
        self, resume: Resume, *, job: Optional[JobPosting] = None, role: str = "", goal: str = "",
    ) -> StrengthenPlan:
        """Advise what would make the résumé + SKILLSET stronger — in general, and, when a
        role / job / career goal is given, for that target. Covers skills, certifications,
        education, experience framing, and positioning. LLM-driven (a career-coach pass) with
        a deterministic fallback so it still gives useful advice if no model is configured.

        Certifications and education may be NEW recommendations (things to earn); skill and
        experience advice is grounded in what the résumé already shows."""
        text = (resume.rendered_text or "").strip()
        target = ""
        if job is not None:
            target = (job.title or "").strip()
            if job.company:
                target = (f"{target} at {job.company}").strip()
        target = target or role.strip() or goal.strip() or (resume.target_role or "").strip()
        is_targeted = bool(job or role.strip() or goal.strip())
        if not text:
            return StrengthenPlan(resume_id=resume.id, target=target, is_targeted=is_targeted,
                                  summary="No résumé text yet — upload or generate one first.")
        reqs = ""
        if job and job.requirements:
            reqs = "\nThe target role lists these requirements: " + ", ".join(job.requirements[:15])
        aim = ((f"Aim the advice at this target: {target}." + reqs) if is_targeted
               else "Give general advice to strengthen this résumé and skillset for the "
                    "candidate's own apparent field and level.")
        try:
            out = self.premium.complete(
                "You are a practical career coach. Read the résumé and advise what would make it "
                "and the candidate's SKILLSET stronger. " + aim + " Cover, where relevant: skills "
                "to add or deepen; CERTIFICATIONS worth earning (name real, well-recognized ones "
                "for this field and level); EDUCATION requirements or enhancements (degrees, "
                "courses, bootcamps); how to frame experience; and positioning. Ground skill and "
                "experience advice in the résumé; certifications and education may be NEW "
                "recommendations. Be specific and realistic — no filler, no inventing the "
                "candidate's history. Give the 6-8 MOST valuable recommendations (not more), "
                "each with a short title and a one- to two-sentence detail.\n"
                'Return ONLY JSON: {"summary": str, "strengths": [str], "top_priorities": [str], '
                '"recommendations": [{"area": "skills|certifications|education|experience|positioning", '
                '"title": str, "detail": str, "priority": "high|medium|low", "for_target": bool}]}.\n\n'
                "Résumé:\n" + text[:5000],
                system="You are a precise, practical career coach. Output only valid JSON.",
                max_tokens=3000,
            )
            data = json.loads(_extract_json(out))
            recs: list[GrowthRecommendation] = []
            for r in (data.get("recommendations") or [])[:20]:
                if not isinstance(r, dict):
                    continue
                area = str(r.get("area", "")).lower().strip()
                if area not in ("skills", "certifications", "education", "experience", "positioning"):
                    area = "skills"
                title, detail = str(r.get("title", "")).strip(), str(r.get("detail", "")).strip()
                if not (title and detail):
                    continue
                pri = str(r.get("priority", "medium")).lower().strip()
                if pri not in ("high", "medium", "low"):
                    pri = "medium"
                recs.append(GrowthRecommendation(
                    area=area, title=title, detail=detail, priority=pri,
                    for_target=bool(r.get("for_target")) if is_targeted else False))
            if recs:
                return StrengthenPlan(
                    resume_id=resume.id, target=target, is_targeted=is_targeted,
                    summary=str(data.get("summary", "")).strip(),
                    strengths=[str(s).strip() for s in (data.get("strengths") or [])[:6] if str(s).strip()],
                    recommendations=recs,
                    top_priorities=[str(s).strip() for s in (data.get("top_priorities") or [])[:4]
                                    if str(s).strip()],
                )
        except Exception:  # noqa: BLE001 - fall back to deterministic advice
            pass
        return self._strengthen_fallback(resume, target=target, is_targeted=is_targeted, job=job)

    def _strengthen_fallback(
        self, resume: Resume, *, target: str, is_targeted: bool, job: Optional[JobPosting],
    ) -> StrengthenPlan:
        """Deterministic strengthening advice (no LLM): missing certifications/education,
        skill gaps vs a target job, and the résumé review's own fixes framed as growth."""
        lower = (resume.rendered_text or "").lower()
        rv = self.review(resume, job=job, narrative=False)
        recs: list[GrowthRecommendation] = []
        if "certif" not in lower and "license" not in lower:
            recs.append(GrowthRecommendation(
                area="certifications", priority="high", for_target=is_targeted,
                title="Add relevant certifications",
                detail="Your résumé lists no certifications. Earning one or two well-recognized "
                       "certifications in your field signals verified, current skills to recruiters"
                       + (f" and matches what {target} roles expect." if is_targeted and target else ".")))
        if not any(w in lower for w in
                   ("bachelor", "master", "b.s", "m.s", "degree", "university", "college", "ph.d", "mba")):
            recs.append(GrowthRecommendation(
                area="education", priority="medium", for_target=is_targeted,
                title="Make your education or training visible",
                detail="No education or formal training is visible. Add your degree, or, if you're "
                       "self-taught, list targeted courses, a bootcamp, or specializations so the "
                       "background is clear."))
        for kw in (rv.missing_keywords or [])[:5]:
            recs.append(GrowthRecommendation(
                area="skills", priority="high", for_target=True,
                title=f"Build or surface: {kw}",
                detail=f"The target role asks for '{kw}', which isn't on your résumé. Add it if you "
                       f"already have it, or plan to learn it."))
        for s in rv.suggestions[:3]:
            recs.append(GrowthRecommendation(
                area="experience" if s.category == "impact" else "positioning",
                priority="medium", for_target=False, title=s.title, detail=s.detail))
        if not recs:
            recs.append(GrowthRecommendation(
                area="positioning", priority="medium", for_target=False,
                title="Sharpen your positioning",
                detail="Lead with a clear headline and a summary that states your target role and "
                       "your top two or three strengths, so recruiters see your fit in seconds."))
        summary = ("Here's how to strengthen your résumé and skillset"
                   + (f" for {target}" if is_targeted and target else "") + ".")
        return StrengthenPlan(
            resume_id=resume.id, target=target, is_targeted=is_targeted, summary=summary,
            strengths=rv.strengths[:5], recommendations=recs,
            top_priorities=[r.title for r in recs[:3]])

    def improve_structured(
        self, resume: Resume, *, instruction: str = "", job: Optional[JobPosting] = None,
        focus_points: Optional[list[str]] = None,
    ) -> ResumeData:
        """Improve a résumé and return it as structured JSON Resume (so improvements
        apply per-field and a template's formatting stays intact). Rewrites highlights
        with the XYZ formula, tightens the summary, quantifies impact -- using ONLY
        facts present. LLM with a deterministic fallback (returns the parsed structure).

        ``focus_points`` are the specific weaknesses the résumé review surfaced (the
        same points the on-screen AI summary is built from), so the improvement
        targets exactly what the user was shown rather than improving in the abstract."""
        text = (resume.rendered_text or "").strip()
        if not text:
            return ResumeData()
        reqs = ""
        if job and job.requirements:
            reqs = "\nTarget role requirements (surface where truthful): " + ", ".join(job.requirements[:12])
        focus = f" Focus improvements toward: {instruction}." if instruction else ""
        points = _focus_points_block(focus_points)
        try:
            out = self.premium.complete(
                "Improve the resume below and return ONLY JSON Resume format (keys: "
                "basics{name,label,email,phone,url,summary,location{city,region}}, "
                "work[{name,position,startDate,endDate,summary,highlights[]}], "
                "education[{institution,area,studyType,startDate,endDate}], skills[{name,keywords[]}]). "
                "Apply the XYZ formula to each highlight (did X, measured by Y, via Z), lead with strong "
                "action verbs in the correct tense (present tense for the current role when it has no end "
                "date or 'Present', past tense for previous roles), quantify impact, and tighten the summary. "
                "Use ONLY facts already "
                "present -- never invent employers, titles, dates, metrics, or skills." + focus + points + reqs +
                "\n\nResume:\n" + text,
                system="You improve resumes and output only valid JSON Resume JSON.",
                max_tokens=4000,
            )
            data = json.loads(_extract_json(out))
            parsed = ResumeData.model_validate(data)
            if parsed.basics.name or parsed.work or parsed.skills:
                return parsed
        except Exception:  # noqa: BLE001 - fall back to the plain parse
            pass
        return self.structure(resume)

    # -- incorporate user-supplied topics/ideas ----------------------------
    def incorporate(
        self, resume: Resume, points: list[str], *, instruction: str = "",
        job: Optional[JobPosting] = None,
    ) -> ResumeData:
        """Weave the candidate's own rough topics/ideas into the résumé and polish
        them into professional bullets (XYZ formula, strong verbs), returning
        structured JSON Resume. The ``points`` are facts the CANDIDATE supplied, so
        they may be added — but nothing beyond them (or the existing résumé) is
        invented. LLM with a deterministic fallback that still includes the points."""
        text = (resume.rendered_text or "").strip()
        pts = [p.strip() for p in (points or []) if p and p.strip()]
        if not text and not pts:
            return ResumeData()
        reqs = ""
        if job and job.requirements:
            reqs = "\nTarget role requirements (surface where truthful): " + ", ".join(job.requirements[:12])
        focus = f" Also focus on: {instruction.strip()}." if instruction.strip() else ""
        ideas = _ideas_block(pts)
        try:
            out = self.premium.complete(
                "Rewrite the resume below and INCORPORATE the candidate's additional points, then "
                "return ONLY JSON Resume format (keys: basics{name,label,email,phone,url,summary,"
                "location{city,region}}, work[{name,position,startDate,endDate,summary,highlights[]}], "
                "education[{institution,area,studyType,startDate,endDate}], skills[{name,keywords[]}]). "
                "Integrate each additional point into the most relevant section (add a section if needed), "
                "written as a strong resume bullet with the XYZ formula and action verbs in the correct "
                "tense (present tense for the current role, past tense for previous roles). Use "
                "ONLY facts already in the resume PLUS the candidate's additional points -- never invent "
                "employers, titles, dates, metrics, or skills beyond what is stated." + focus + ideas + reqs +
                "\n\nResume:\n" + text,
                system="You improve resumes, incorporate the candidate's own notes, and output only valid JSON Resume JSON.",
                max_tokens=4000,
            )
            data = json.loads(_extract_json(out))
            parsed = ResumeData.model_validate(data)
            if parsed.basics.name or parsed.work or parsed.skills:
                return parsed
        except Exception:  # noqa: BLE001 - fall back to a deterministic merge
            pass
        # Deterministic fallback: parse the résumé and append the points so they're
        # never lost (as work highlights, else into the summary).
        data = self.structure(resume)
        if pts:
            if data.work:
                data.work[0].highlights = list(data.work[0].highlights) + pts
            else:
                extra = " ".join(pts)
                data.basics.summary = (f"{data.basics.summary} {extra}".strip()
                                       if data.basics.summary else extra)
        return data

    # -- evidence mining: prompts for the user's company AI, then extract ---
    def evidence_prompts(
        self, resume: Optional[Resume] = None, *, role: str = "", job: Optional[JobPosting] = None
    ) -> list[dict]:
        """Prompts the user pastes into their COMPANY AI assistant — one with access to
        their work email, chat/Teams, calendar and docs — to surface concrete,
        résumé-worthy evidence of their work (accomplishments, projects, metrics,
        recognition). They run these there and bring the output back for us to polish
        into bullets. Deterministic and privacy-preserving: we never touch the company
        data; the user copies the prompt out and pastes results back. No LLM needed.

        ``role`` personalises the wording; if omitted it's derived from the résumé.
        When a target ``job`` is given, a role-alignment prompt is appended."""
        role = (role or "").strip()
        if not role and resume is not None:
            try:
                basics = self.structure(resume).basics
                role = (basics.label or "").strip()
                if not role:
                    struct = self.structure(resume)
                    role = (struct.work[0].position or "").strip() if struct.work else ""
            except Exception:  # noqa: BLE001
                role = ""
        role_phrase = f"my role as {role}" if role else "my role"
        window = "the last 12 months"
        prompts = [
            {"category": "Accomplishments & impact", "title": "Top accomplishments with metrics",
             "prompt": f"Search my sent emails, chat/Teams messages and calendar from {window}. List my "
                       f"top 10 accomplishments in {role_phrase}. For each, write one sentence with the "
                       "specific result and any numbers (%, $, time saved, users, revenue, scale), and note "
                       "the project and exactly what I did. Only include work clearly attributable to me."},
            {"category": "Projects & ownership", "title": "Projects I led or owned",
             "prompt": f"From my email, Teams and calendar over {window}, list the projects I led or owned. "
                       "For each: the goal, my responsibilities, the outcome, the timeline, and any "
                       "measurable results. Mark which ones I drove end-to-end."},
            {"category": "Metrics & results", "title": "Quantified results",
             "prompt": "Find every concrete metric tied to my work in my emails and Teams messages — "
                       "percentages, dollar amounts, time saved, performance gains, adoption, headcount, "
                       "SLAs. For each, give the before/after and the initiative it came from."},
            {"category": "Leadership & collaboration", "title": "Leadership and mentoring",
             "prompt": "From my messages and meetings, summarise where I showed leadership: people I "
                       "mentored or managed, cross-team initiatives I coordinated, decisions I drove, and "
                       "blockers or conflicts I resolved. Include specifics and outcomes."},
            {"category": "Recognition & feedback", "title": "Praise and recognition",
             "prompt": "Search my email and Teams for praise, thank-yous, positive feedback, awards or "
                       "recognition I received. Quote the source and date, and summarise what it was for."},
            {"category": "Skills & tools", "title": "Skills and tools I actually used",
             "prompt": "From my work over the last year, list the technologies, tools, methods and domains I "
                       "actually used, each with a concrete example of how I used it. Rank by how central "
                       "each was to my work."},
            {"category": "Scope & scale", "title": "The scope I operated at",
             "prompt": "Summarise the scope I worked at: team/org size, budget or systems I was responsible "
                       "for, number of stakeholders or customers, and product or geographic breadth. Use "
                       "concrete numbers where available."},
        ]
        if job is not None:
            reqs = ", ".join((job.requirements or [])[:10]) or f"the {job.title} role"
            prompts.append({
                "category": "Target-role alignment", "title": f"Evidence for {job.title}",
                "prompt": f"I'm targeting a {job.title} role. From my email, Teams and calendar, find "
                          f"concrete evidence that I've done work relevant to: {reqs}. For each, give a "
                          "specific example with the result and any metrics — or say I have no clear "
                          "evidence for it."})
        # Ask the user's external AI to keep each answer concise + paste-ready, so the
        # result imports cleanly and isn't cut off by input limits on the way back in.
        for p in prompts:
            p["prompt"] = p["prompt"].rstrip() + " " + _EVIDENCE_FORMAT
        return prompts

    def extract_evidence(self, text: str) -> list[str]:
        """Turn the raw output a user pasted from their company AI into clean, discrete,
        résumé-worthy data points (one accomplishment/fact each, metrics preserved).
        Extract-only — never invents; the points then feed :meth:`incorporate`.

        Large pastes are CHUNKED and each chunk extracted in full (no silent truncation),
        then merged + de-duplicated. LLM per chunk with a deterministic bullet/line split
        fallback. A wall-clock budget bounds the total LLM time: once it's spent, remaining
        chunks are split deterministically (no LLM) so a big paste on a slow provider can't
        stack many per-call timeouts. Capped at 40 points."""
        text = (text or "").strip()
        if not text:
            return []
        points: list[str] = []
        deadline = time.monotonic() + _EVIDENCE_LLM_BUDGET_S
        for chunk in _chunk_text(text, _EVIDENCE_CHUNK)[:_EVIDENCE_MAX_CHUNKS]:
            if time.monotonic() < deadline:
                points.extend(self._extract_evidence_chunk(chunk))
            else:  # budget spent -> deterministic only, no more LLM calls
                points.extend(_evidence_split(chunk))
        return _dedupe_points(points)[:40]

    def _extract_evidence_chunk(self, text: str) -> list[str]:
        """Extract résumé-worthy points from ONE bounded chunk (already within the input
        budget): LLM with a deterministic bullet/line-split fallback."""
        text = (text or "").strip()
        if not text:
            return []
        try:
            out = self.premium.complete(
                "From the notes below (a person's work history and company information pulled from their "
                "tools), extract the discrete, résumé-worthy accomplishments, initiatives, and metrics as a "
                "JSON array of short strings — one clear fact per string, each stating what was achieved and "
                "the measurable result if given. Preserve numbers exactly. Merge duplicates. Drop greetings, "
                "signatures, and boilerplate, but KEEP company-, team-, and project-level achievements too "
                "(they will be framed as the person's contribution later). Never invent anything. Return "
                "ONLY a JSON array of strings."
                "\n\nNotes:\n" + text,
                system="You extract concise resume accomplishment points and output only a JSON array of strings.",
                max_tokens=900,
            )
            data = json.loads(_extract_json_array(out))
            if isinstance(data, list):  # a valid array -> trust it, even when empty
                return _dedupe_points([str(p).strip() for p in data if str(p).strip()])
        except Exception:  # noqa: BLE001 - fall back only on error / non-array output
            pass
        return _evidence_split(text)

    def cluster_evidence(
        self,
        points: list[str],
        *,
        job: Optional[JobPosting] = None,
        avoid: Optional[list[str]] = None,
    ) -> list[dict]:
        """Group related evidence points into themes and synthesize ONE overarching,
        résumé-worthy statement per group — so the user works with a few strong concepts
        instead of many line-by-line facts. The overarching statement is INFERRED from the
        group's points (synthesis, not a list), using ONLY the supplied facts (never
        invents), preserving numbers. LLM with a deterministic keyword-clustering fallback.
        Returns [{theme, summary, points:[supporting points]}].

        ``avoid`` is accomplishments already on the résumé or suggested before, so the
        synthesized statements favor NEW, complementary ground rather than restating them."""
        pts = [p.strip() for p in (points or []) if p and p.strip()][:40]
        if not pts:
            return []
        reqs = ""
        if job and job.requirements:
            reqs = "\nFavor themes relevant to this target role: " + (job.title or "") + \
                   " — " + ", ".join(job.requirements[:10])
        avoid = [a.strip() for a in (avoid or []) if a and a.strip()]
        if avoid:
            reqs += ("\nThese accomplishments are ALREADY covered (on the résumé or suggested before) — "
                     "favor themes that add something NEW and complementary, and don't just restate them:\n"
                     + "\n".join(f"- {a}" for a in avoid[:30]))
        try:
            out = self.premium.complete(
                "Group the résumé evidence points below into as many distinct themes as the "
                "accomplishments genuinely warrant (up to 14) — keep separate accomplishments in "
                "separate themes rather than over-merging them, so a rich paste yields several "
                "strong bullets, not just a few. For "
                "each theme write ONE strong, specific résumé-worthy statement that captures the "
                "OVERARCHING accomplishment across its points (synthesize the common idea — do not "
                "just concatenate or list), preserving any numbers; and list the exact source "
                "points it draws from. PERSONALIZE every statement so it reads as the USER'S own "
                "résumé accomplishment or significant CONTRIBUTION — always connect the user to the "
                "work. When a point is a company-, team-, or organization-level achievement rather "
                "than clearly the user's individual work, do NOT claim they solely did it: use honest "
                "contribution/association framing such as 'Contributed to', 'Instrumental in', "
                "'Supported', 'Played a key role in', 'Helped drive', or 'Part of the team that'. Keep "
                "the numbers and attribute them as context the user contributed to; never fabricate "
                "sole personal credit for organizational results. "
                "Use ONLY facts present in the points — never invent "
                "employers, titles, dates, metrics, or skills. Return ONLY a JSON array: "
                '[{"theme":<short label>,"summary":<one overarching sentence>,'
                '"points":[<verbatim source points>]}].' + reqs +
                "\n\nPoints:\n" + "\n".join(f"- {p}" for p in pts),
                system="You cluster and synthesize résumé accomplishments and output only a JSON array.",
                max_tokens=1300,
            )
            groups = _coerce_groups(json.loads(_extract_json_array(out)), pts)
            if groups:
                return groups
        except Exception:  # noqa: BLE001 - fall back to deterministic clustering
            pass
        return _cluster_points_fallback(pts)

    def suggest_edits(
        self,
        resume: Resume,
        context: str,
        *,
        job: Optional[JobPosting] = None,
        avoid: Optional[list[str]] = None,
    ) -> list[dict]:
        """Read arbitrary pasted ``context`` (notes, a job description, feedback, raw
        work data) against the résumé and propose specific, reviewable edits — things
        to ADD, REMOVE, or REWORD — each with the exact existing text to change so the
        change can be applied and approved individually. Suggest-only; nothing is
        changed here. Uses ONLY facts in the résumé or the pasted context (never invents).
        Returns a list of {action, section, before, after, rationale}. LLM with an empty
        deterministic fallback (no guessing).

        ``avoid`` is bullets that already exist OR were suggested in a previous intake, so
        the new bullets COMPLEMENT them instead of restating them: the LLM is told to fill
        gaps, and any ``add`` that still merely duplicates an existing/prior bullet is
        dropped deterministically (via :func:`match_bullets`)."""
        text = (resume.rendered_text or "").strip()
        ctx = (context or "").strip()
        if not text or not ctx:
            return []
        avoid = [a.strip() for a in (avoid or []) if a and a.strip()]
        reqs = ""
        if job and job.requirements:
            reqs = "\nTarget role: " + (job.title or "") + " — requirements: " + ", ".join(job.requirements[:12])
        avoid_block = ""
        if avoid:
            avoid_block = (
                "\n\nAlready on the résumé or suggested in a PREVIOUS round — do NOT restate or "
                "lightly reword these; only add bullets that COMPLEMENT them with a different "
                "accomplishment, dimension, or metric:\n" + "\n".join(f"- {a}" for a in avoid[:40])
            )
        try:
            out = self.premium.complete(
                "You are editing a résumé using the user's pasted notes. Propose specific edits as a "
                "JSON array; each item: {\"action\":\"add\"|\"remove\"|\"reword\", \"section\":<e.g. "
                "Summary/Experience/Skills>, \"before\":<the EXACT existing résumé text to change, "
                "copied verbatim; empty for add>, \"after\":<the new text; empty for remove>, "
                "\"rationale\":<one short reason>}. 'add' = a new bullet justified by the notes that "
                "COMPLEMENTS the résumé (fills a gap — a different accomplishment, scope, or metric — "
                "never a restatement of an existing or already-suggested bullet); 'remove' = drop "
                "weak/irrelevant/duplicate existing text; 'reword' = tighten/quantify existing text. "
                "PERSONALIZE every 'add' so it reads as the USER'S own accomplishment or significant "
                "CONTRIBUTION — always connect the user to the work. For a company-, team-, or "
                "organization-level achievement, do NOT claim sole ownership: use honest contribution "
                "framing ('Contributed to', 'Instrumental in', 'Supported', 'Played a key role in', "
                "'Helped drive', 'Part of the team that'). Keep numbers but never fabricate sole "
                "personal credit for organizational results. "
                "For remove/reword, 'before' MUST be copied verbatim from the résumé so it can be "
                "located. Use ONLY facts present in the résumé or the notes — never invent employers, "
                "titles, dates, metrics, or skills. Return ONLY the JSON array (max 20)." + reqs + avoid_block +
                "\n\nRésumé:\n" + text + "\n\nPasted notes:\n" + ctx,
                system="You suggest precise, verifiable résumé edits that complement the résumé and output only a JSON array.",
                max_tokens=2400,
            )
            edits = _coerce_edits(json.loads(_extract_json_array(out)))
        except Exception:  # noqa: BLE001 - no guessing on failure
            return []
        # Complement guard (deterministic): an 'add' that just restates a bullet already on
        # the résumé or suggested before is not complementary -> drop it. reword/remove stay.
        guard = [b["text"] for b in extract_resume_bullets(text)] + avoid
        adds = [e for e in edits if (e.get("action") or "").lower() == "add" and (e.get("after") or "").strip()]
        if guard and adds:
            targets = [{"line": g, "text": _strip_inline_md(g)} for g in guard]
            dup = {
                id(e) for e, m in zip(adds, match_bullets([e["after"] for e in adds], targets, threshold=0.6))
                if m["recommend"] == "replace"
            }
            edits = [e for e in edits if id(e) not in dup]
        return edits

    def suggest_from_review(
        self,
        resume: Resume,
        review: "ResumeReview",
        *,
        job: Optional[JobPosting] = None,
        avoid: Optional[list[str]] = None,
    ) -> list[dict]:
        """Turn the résumé's own *critique* (a :class:`ResumeReview`) into concrete,
        apply-able edits — no pasted notes required. Each finding ("quantify impact",
        "swap weak verbs", "cover the job's requirements") becomes a specific
        ``reword``/``add`` with the EXACT line to change, so the assistant can OFFER
        them and the user can accept each one (→ ``/apply-edits`` → ``/versions``).

        Honesty rules match :meth:`suggest_edits`: use ONLY facts already in the résumé
        (and, for tailoring, the job's own name + stated requirements). Never fabricate a
        number — when a bullet SHOULD be quantified but the résumé has no figure, the
        reword inserts a **bracketed placeholder** (e.g. ``[add %]``) for the user to
        fill, not an invented metric. Returns ``[{action, section, before, after,
        rationale}]``; LLM-backed with an empty deterministic fallback (no guessing)."""
        text = (resume.rendered_text or "").strip()
        if not text:
            return []
        findings = [f"{s.title}: {s.detail}" for s in (review.suggestions or [])][:8]
        if not findings and not (job and getattr(job, "requirements", None)):
            return []
        critique = "\n".join(f"- {f}" for f in findings) or "- Tighten and tailor the résumé."
        tailor = ""
        if job:
            miss = ", ".join((review.missing_keywords or [])[:8])
            tailor = (
                "\n\nTAILORING — target role: " + (job.title or "this role")
                + (f" at {job.company}" if getattr(job, "company", "") else "")
                + ". Where the résumé has a summary/objective or profile line, reword it to "
                "name the target role" + (f" and the company '{job.company}'" if getattr(job, "company", "") else "")
                + " so it reads as written for this job. "
                + (f"Surface these requirements the résumé is missing IF its facts legitimately support them (never claim experience that isn't there): {miss}." if miss else "")
            )
        avoid = [a.strip() for a in (avoid or []) if a and a.strip()]
        avoid_block = ""
        if avoid:
            avoid_block = (
                "\n\nAlready on the résumé or suggested before — do NOT restate; only add a line "
                "that COMPLEMENTS these with a different accomplishment or metric:\n"
                + "\n".join(f"- {a}" for a in avoid[:40])
            )
        try:
            out = self.premium.complete(
                "You are improving a résumé by acting on a reviewer's critique. For each point, "
                "propose a specific edit as a JSON array; each item: {\"action\":\"add\"|\"remove\"|"
                "\"reword\", \"section\":<e.g. Summary/Experience/Skills>, \"before\":<the EXACT "
                "existing résumé text to change, copied verbatim; empty for add>, \"after\":<the new "
                "text; empty for remove>, \"rationale\":<which critique point this fixes, one short "
                "line>}. 'reword' = rewrite a specific weak/generic/duplicated line stronger — lead "
                "with an action verb and keep it truthful. 'add' = a line the résumé's own facts "
                "justify that fills a gap the critique names. "
                "QUANTIFY HONESTLY: when a line should show a number but the résumé states none, keep "
                "the real wording and append a BRACKETED PLACEHOLDER for the user to fill — e.g. "
                "'[add %]', '[# of people]', '[$ amount]' — NEVER invent a figure. "
                "Use ONLY facts present in the résumé" + (" or the target job's name/requirements" if job else "")
                + " — never invent employers, titles, dates, metrics, or skills. For reword/remove, "
                "'before' MUST be copied verbatim from the résumé so it can be located. Return ONLY the "
                "JSON array (max 12)."
                + tailor + avoid_block
                + "\n\nReviewer's critique:\n" + critique
                + "\n\nRésumé:\n" + text,
                system="You convert résumé critique into precise, verifiable, apply-able edits and output only a JSON array.",
                max_tokens=2200,
            )
            edits = _coerce_edits(json.loads(_extract_json_array(out)))
        except Exception:  # noqa: BLE001 - no guessing on failure
            return []
        # Complement guard: an 'add' that merely restates an existing bullet is dropped.
        guard = [b["text"] for b in extract_resume_bullets(text)] + avoid
        adds = [e for e in edits if (e.get("action") or "").lower() == "add" and (e.get("after") or "").strip()]
        if guard and adds:
            targets = [{"line": g, "text": _strip_inline_md(g)} for g in guard]
            dup = {
                id(e) for e, m in zip(adds, match_bullets([e["after"] for e in adds], targets, threshold=0.6))
                if m["recommend"] == "replace"
            }
            edits = [e for e in edits if id(e) not in dup]
        return edits

    def is_formatting_instruction(self, instruction: str) -> bool:
        """True when the instruction is a pure formatting op (bold/unbold/bullets),
        so it is handled deterministically and needs no LLM anywhere in the flow."""
        return bool(_format_intent(instruction or ""))

    def format_change_summary(self, instruction: str, applied: int = 0) -> str:
        """A deterministic changelog line for a formatting edit, so the version can be
        saved without an LLM call (keeps /ai-edit instant even when the LLM is slow)."""
        phrase = _FMT_SUMMARY.get(_format_intent(instruction or ""), "Formatting update")
        if applied:
            return f"{phrase} ({applied} line{'s' if applied != 1 else ''})"
        return phrase

    def targeted_edits(
        self, resume: Resume, instruction: str, *, job: Optional[JobPosting] = None
    ) -> list[dict]:
        """The MINIMAL edits on a résumé that satisfy a single user instruction."""
        return self.targeted_edits_text(resume.rendered_text or "", instruction, job=job)

    def targeted_edits_text(
        self, text: str, instruction: str, *, job: Optional[JobPosting] = None, kind: str = "resume"
    ) -> list[dict]:
        """The MINIMAL edits that satisfy a single user instruction on any document text
        (``kind`` = "resume" | "cover letter") — change only what's asked and leave
        everything else untouched. Small, fast LLM output (just the edits, not a full
        rewrite). Returns [{action, section, before, after, rationale}]. Uses ONLY facts
        present (plus wording the instruction supplies); empty on failure (no guessing).
        Runs on the premium tier so every Ask-AI edit — résumé and cover letter, the
        minimal pass and the whole-document fallback alike — uses the same model."""
        text = (text or "").strip()
        instruction = (instruction or "").strip()
        if not text or not instruction:
            return []
        # Deterministic pass for pure-formatting ops (bold/unbold/bullets) -- reliable
        # where the LLM often leaves the markup untouched. None => not a formatting op.
        fmt = format_edits(text, instruction)
        if fmt is not None:
            return fmt
        reqs = ""
        if job and job.requirements:
            reqs = "\nTarget role: " + (job.title or "") + " - " + ", ".join(job.requirements[:10])
        doc = kind if kind in ("resume", "cover letter") else "resume"
        try:
            out = self.premium.complete(
                f"Apply ONLY this instruction to the {doc}, changing nothing else: \"" + instruction
                + "\". Return the minimal set of edits as a JSON array; each item: {\"action\":\"add\"|"
                "\"remove\"|\"reword\", \"section\":<the section it's in>, \"before\":<the EXACT "
                f"existing {doc} text to change, copied verbatim; empty for add>, \"after\":<the new text; "
                "empty for remove>, \"rationale\":<one short reason>}. Make the fewest edits that satisfy the "
                "instruction and leave all other content, wording, and order unchanged. For remove/reword, "
                "'before' MUST be copied verbatim so it can be located. Use ONLY facts already present (plus "
                "wording the instruction explicitly provides) - never invent facts. Return ONLY the JSON "
                "array." + reqs +
                f"\n\n{doc.capitalize()}:\n" + text,
                system=f"You make precise, minimal {doc} edits and output only a JSON array.",
                max_tokens=1400,
            )
            return _coerce_edits(json.loads(_extract_json_array(out)))
        except Exception:  # noqa: BLE001 - no guessing on failure
            return []

    def apply_instruction_text(
        self, text: str, instruction: str, *, job: Optional[JobPosting] = None, kind: str = "resume"
    ) -> str:
        """Apply a free-text instruction to the WHOLE document and return the full revised
        text. This is the fallback for ``/ai-edit`` when targeted edits can't be located, so
        a user's instruction is never silently ignored. Preserves every other section/line
        verbatim; uses only facts present (plus wording the instruction supplies). Returns
        the revised text, or "" on failure (caller then leaves the document unchanged)."""
        text = (text or "").strip()
        instruction = (instruction or "").strip()
        if not text or not instruction:
            return ""
        doc = kind if kind in ("resume", "cover letter") else "resume"
        reqs = ""
        if job and job.requirements:
            reqs = "\nTarget role: " + (job.title or "") + " - " + ", ".join(job.requirements[:10])
        try:
            out = self.premium.complete(
                f"Apply this instruction to the {doc} and return the COMPLETE revised {doc}. "
                "Preserve EVERY section and every other line exactly as-is (same content, same "
                "order, same wording) except where the instruction requires a change — do not "
                "drop, shorten, summarize, or reorder unrelated content. Use ONLY facts already "
                "present (plus wording the instruction explicitly provides); never invent "
                "employers, titles, dates, metrics, or skills. Return ONLY the full revised "
                f"{doc} text — no commentary, no code fences.\n\nInstruction: " + instruction + reqs +
                f"\n\n{doc.capitalize()}:\n" + text,
                system=f"You revise a {doc} per one instruction and output only the full revised document.",
                max_tokens=4000,
            )
            out = (out or "").strip()
            if out.startswith("```"):  # strip an accidental code fence
                lines = out.split("\n")[1:]
                if lines and lines[-1].strip().startswith("```"):
                    lines = lines[:-1]
                out = "\n".join(lines).strip()
            return out
        except Exception:  # noqa: BLE001 - no guessing on failure
            return ""

    def incorporate_cover_letter(
        self, cover_letter: CoverLetter, points: list[str], *, instruction: str = "",
        job: Optional[JobPosting] = None,
    ) -> CoverLetterData:
        """Weave the candidate's own topics/ideas into the cover letter and polish
        them into the structured letter shape. Uses only the letter's facts plus the
        supplied points; LLM with a deterministic fallback that appends the points."""
        text = (cover_letter.content or "").strip()
        pts = [p.strip() for p in (points or []) if p and p.strip()]
        if not text and not pts:
            return CoverLetterData()
        ctx = f"\nTarget role: {job.title} at {job.company}." if job else ""
        focus = f" Also focus on: {instruction.strip()}." if instruction.strip() else ""
        ideas = _ideas_block(pts)
        try:
            out = self.premium.complete(
                "Rewrite the cover letter below and INCORPORATE the candidate's additional points, then "
                "return ONLY JSON with " + self._CL_KEYS + ". " + _CL_STANDARD + " Always fill the "
                "'salutation' and 'closing'/'signature' keys. Work each point naturally into the body, "
                "backing a claim with a concrete result where the candidate gave one. Use ONLY facts "
                "already present PLUS the candidate's additional points -- never invent employers, "
                "achievements, or metrics beyond what is stated." + focus + ideas + ctx +
                "\n\nCover letter:\n" + text[:3000],
                system="You improve cover letters, incorporate the candidate's own notes, and output only valid JSON.",
                max_tokens=1400,
            )
            data = json.loads(_extract_json(out))
            parsed = CoverLetterData.model_validate(data)
            if parsed.paragraphs or parsed.salutation:
                return parsed
        except Exception:  # noqa: BLE001
            pass
        data = self.structure_cover_letter(cover_letter)
        if pts:
            data.paragraphs = list(data.paragraphs) + [" ".join(pts)]
        return data

    # -- version change summary --------------------------------------------
    def summarize_change_fast(
        self, old: str, new: str, *, instruction: str = "", job: Optional[JobPosting] = None
    ) -> str:
        """A deterministic 1-line changelog (word-count trend) — no LLM, so it never
        adds latency to an edit's critical path. ASCII output."""
        old, new = (old or "").strip(), (new or "").strip()
        if not new:
            return ""
        ow, nw = len(_WORD_RE.findall(old)), len(_WORD_RE.findall(new))
        delta = nw - ow
        trend = "Expanded" if delta > 20 else ("Tightened" if delta < -20 else "Revised")
        base = trend
        if instruction:
            base += f" to {instruction.strip().rstrip('.').lower()}"
        elif job:
            base += f" for {job.title}"
        return f"{base} (~{ow} -> ~{nw} words)."

    def summarize_change(
        self, old: str, new: str, *, instruction: str = "", job: Optional[JobPosting] = None
    ) -> str:
        """A 1-2 sentence summary of what changed from ``old`` to ``new`` (for a saved
        version). LLM when available, deterministic fallback otherwise. ASCII output.

        NB: this makes a (bounded) LLM call — callers on a latency-sensitive path
        (e.g. applying an edit) should use :meth:`summarize_change_fast` instead."""
        old, new = (old or "").strip(), (new or "").strip()
        if not new:
            return ""
        try:
            prompt = (
                f"Instruction: {instruction or 'general revision'}\n"
                + (f"Target role: {job.title} at {job.company}\n" if job else "")
                + f"OLD document:\n{old[:2000]}\n\nNEW document:\n{new[:2000]}\n\n"
                "In 1-2 sentences, summarize what changed from OLD to NEW (tone, emphasis, "
                "keywords, length). Be specific and concise; plain ASCII."
            )
            out = self.llm.complete(prompt, system=_CHANGE_SYSTEM, max_tokens=150).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001 - never break versioning on the LLM
            pass
        return self.summarize_change_fast(old, new, instruction=instruction, job=job)

    # -- cover letters ------------------------------------------------------
    def review_cover_letter(
        self, cover_letter: CoverLetter, *, job: Optional[JobPosting] = None, narrative: bool = True
    ) -> CoverLetterReview:
        text = (cover_letter.content or "").strip()
        wc = len(_WORD_RE.findall(text))
        lower = text.lower()
        if wc == 0:
            return CoverLetterReview(
                cover_letter_id=cover_letter.id,
                summary="No cover-letter text yet — upload or generate one first.",
            )

        suggestions: list[ResumeSuggestion] = []
        strengths: list[str] = []

        # Length — cover letters read best around 150–400 words.
        if wc < 120:
            suggestions.append(ResumeSuggestion(
                category="length", severity="important", title="Add substance",
                detail=f"At ~{wc} words this is thin. Add a specific, relevant "
                       "achievement and why this role/company.",
            ))
        elif wc > 500:
            suggestions.append(ResumeSuggestion(
                category="length", severity="suggestion", title="Tighten it",
                detail=f"At ~{wc} words it's long. Aim for 250-400 -- recruiters skim.",
            ))
        else:
            strengths.append("Good length for a cover letter.")

        # Clichés / generic phrasing.
        hits = [c for c in _CL_CLICHES if c in lower]
        if hits:
            suggestions.append(ResumeSuggestion(
                category="clarity", severity="important",
                title="Cut generic phrases",
                detail="Replace cliches like " + ", ".join(f'"{h}"' for h in hits[:3]) +
                       " with specific, personal detail.",
            ))

        # Specificity — a concrete achievement (numbers) lands.
        if not _METRIC_RE.search(text):
            suggestions.append(ResumeSuggestion(
                category="impact", severity="suggestion",
                title="Add a concrete result",
                detail="Include one measurable achievement (a %, number, or outcome) "
                       "to stand out from generic letters.",
            ))
        else:
            strengths.append("Backs claims with a concrete result.")

        # Personalization to the target job.
        if job:
            if job.company and job.company.lower() not in lower:
                suggestions.append(ResumeSuggestion(
                    category="structure", severity="critical",
                    title=f"Name the company",
                    detail=f"Mention {job.company} explicitly -- a letter that could go to "
                           "any employer reads as mass-applied.",
                ))
            elif job.company:
                strengths.append("Personalized to the company.")

        # Opening salutation present? Every cover letter must open with one
        # ('Dear Hiring Manager,' / 'Dear <name>,'). A free-text AI edit can drop it.
        has_salutation = bool(
            _SALUTATION_RE.search(text)
        )
        if not has_salutation:
            suggestions.append(ResumeSuggestion(
                category="structure", severity="important", title="Add an opening salutation",
                detail="Open with a salutation on its own line -- 'Dear Hiring Manager,' "
                       "or 'Dear <name>,' when you know it. A letter with no greeting "
                       "reads as unfinished.",
            ))
        else:
            strengths.append("Opens with a proper salutation.")

        # Sign-off present?
        if not any(s in lower for s in ("sincerely", "regards", "best,", "thank you")):
            suggestions.append(ResumeSuggestion(
                category="structure", severity="suggestion", title="Add a proper close",
                detail="End with a courteous sign-off (e.g. 'Sincerely, <name>').",
            ))

        score = 100
        score -= 12 if (wc < 120 or wc > 500) else 0
        score -= 10 if hits else 0
        score -= 10 if not _METRIC_RE.search(text) else 0
        score -= 15 if (job and job.company and job.company.lower() not in lower) else 0
        score = max(0, min(100, score))

        summary = self._cl_summary(cover_letter, job, score, strengths, suggestions) if narrative else ""
        content_summary = self._cl_content_summary(cover_letter) if narrative else ""
        has_metric = bool(_METRIC_RE.search(text))
        personalized = bool(job and job.company and job.company.lower() in lower)
        has_close = any(s in lower for s in ("sincerely", "regards", "best,", "thank you"))
        ratings = self._cl_ratings(wc, hits, has_metric, job, personalized, has_close)
        return CoverLetterReview(
            cover_letter_id=cover_letter.id,
            score=score,
            grade=_grade(score),
            summary=summary,
            content_summary=content_summary,
            ratings=ratings,
            strengths=strengths,
            suggestions=sorted(
                suggestions,
                key=lambda s: {"critical": 0, "important": 1, "suggestion": 2}[s.severity],
            ),
            word_count=wc,
        )

    def _cl_ratings(self, wc, cliche_hits, has_metric, job, personalized, has_close) -> list[QualityRating]:
        """Rate a cover letter against the standards recruiters screen on."""
        ratings: list[QualityRating] = []

        # Length — best around 150-400 words.
        if 150 <= wc <= 400:
            s, note = 95, f"~{wc} words: on-target length."
        elif 120 <= wc < 150 or 400 < wc <= 500:
            s, note = 75, f"~{wc} words: a little {'short' if wc < 150 else 'long'}."
        else:
            s = 50
            note = f"~{wc} words: {'too short' if wc < 150 else 'too long'} to land well."
        ratings.append(_rating("Length", s, note))

        # Specificity & impact — a concrete, measurable result.
        if has_metric:
            s, note = 90, "Backs a claim with a concrete result."
        else:
            s, note = 55, "No measurable achievement to stand out."
        ratings.append(_rating("Specificity & impact", s, note))

        # Personalization — names the target company.
        if job and job.company:
            if personalized:
                s, note = 95, "Names the target company."
            else:
                s, note = 40, "Does not name the company; reads as mass-applied."
        else:
            s, note = 70, "Add a target job to score personalization precisely."
        ratings.append(_rating("Personalization", s, note))

        # Clarity — free of generic clichés.
        if cliche_hits:
            s, note = 55, f"Uses {len(cliche_hits)} generic phrase(s) worth cutting."
        else:
            s, note = 92, "Avoids generic cliches."
        ratings.append(_rating("Clarity", s, note))

        # Structure — a proper courteous close.
        if has_close:
            s, note = 90, "Ends with a courteous sign-off."
        else:
            s, note = 60, "Add a courteous sign-off to close."
        ratings.append(_rating("Structure", s, note))
        return ratings

    def _cl_content_summary(self, cover_letter: CoverLetter) -> str:
        """A factual summary of WHAT the cover letter says (its pitch)."""
        text = (cover_letter.content or "").strip()
        if not text:
            return ""
        try:
            out = self.llm.complete(
                f"Cover letter:\n{text[:2500]}\n\nIn 1-2 sentences, summarize WHAT this cover letter "
                "argues: the role/company it targets and the candidate's main pitch. Summarize only; "
                "do not evaluate or give advice.",
                system="You summarize cover letters factually and concisely.",
                max_tokens=140,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001
            pass
        return "Cover letter presenting the candidate's interest and relevant background for the role."

    def _cl_summary(self, cl, job, score, strengths, suggestions) -> str:
        try:
            prompt = (
                f"Cover letter (excerpt):\n{(cl.content or '')[:2000]}\n\n"
                f"Target role: {job.title if job else 'general'} at "
                f"{job.company if job else 'the company'}\n"
                f"Score: {score}/100. Top issues: "
                + ("; ".join(f"{s.title} ({s.detail})" for s in suggestions[:4]) or "none")
                + "\n\nWrite a candid one-paragraph assessment (3-5 sentences). Lead with the "
                "highest-leverage fix, judge whether it opens with a specific hook, names the "
                "company/role, backs a claim with a concrete result, and avoids cliches. Cite "
                "specifics; no generic praise."
            )
            out = self.llm.complete(prompt, system=_EXPERT_REVIEWER, max_tokens=240).strip()
            if out:
                return soften_tone(out)
        except Exception:  # noqa: BLE001
            pass
        top = suggestions[0].title.lower() if suggestions else "a few small refinements"
        return (
            f"This cover letter scores {score}/100. "
            + (f"Strengths: {strengths[0].lower()} " if strengths else "")
            + (f"The biggest opportunity is to {top}." if suggestions else "It's in good shape.")
        )

    def cl_qualifications(
        self, cover_letter: CoverLetter, job: JobPosting, *,
        fit_score: int, addressed: list[str], missing: list[str],
    ) -> str:
        """A short perspective on how well the cover letter targets THIS job — whether
        it speaks to the company/role and what it should address. LLM with fallback."""
        text = (cover_letter.content or "").strip()
        if not text:
            return ""
        try:
            out = self.premium.complete(
                f"Job: {job.title} at {job.company}\n"
                f"Job requirements: {', '.join(job.requirements[:12]) or 'n/a'}\n"
                f"Cover letter:\n{text[:2000]}\n\n"
                f"Addresses: {', '.join(addressed[:8]) or 'n/a'}. "
                f"Not yet mentioned: {', '.join(missing[:8]) or 'none'}.\n"
                "In 2-3 sentences, give a candid perspective on how well this cover letter targets THIS "
                "role -- whether it speaks to the company and the job's needs, and what it should address. "
                "Do not restate the score.",
                system="You assess how well a cover letter targets a specific job, candidly and concisely.",
                max_tokens=170,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001 - never break on the LLM
            pass
        parts = [f"This letter scores {fit_score}/100 for {job.title} at {job.company}."]
        if job.company and job.company.lower() not in text.lower():
            parts.append(f"It does not name {job.company}, so it reads as generic.")
        if missing:
            parts.append("Consider addressing " + ", ".join(missing[:4]) + ".")
        elif addressed:
            parts.append("It already speaks to " + ", ".join(addressed[:4]) + ".")
        return " ".join(parts)

    _CL_KEYS = (
        "keys: name, contact[], date, company, role, salutation, paragraphs[], closing, signature"
    )

    def structure_cover_letter(self, cover_letter: CoverLetter) -> CoverLetterData:
        """Parse a cover letter into the structured shape the templates render."""
        text = (cover_letter.content or "").strip()
        if not text:
            return CoverLetterData()
        try:
            out = self.llm.complete(
                "Extract the cover letter below into JSON with " + self._CL_KEYS + ". Use empty "
                "strings/arrays when unknown. Do NOT invent anything.\n\nCover letter:\n" + text[:3000],
                system="You extract structured data from cover letters and output only JSON.",
                max_tokens=1200,
            )
            data = json.loads(_extract_json(out))
            parsed = CoverLetterData.model_validate(data)
            if parsed.paragraphs or parsed.salutation or parsed.name:
                return parsed
        except Exception:  # noqa: BLE001
            pass
        # Deterministic fallback: split into paragraphs, detect salutation/closing.
        blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
        salutation = next((b for b in blocks if b.lower().startswith(("dear", "to whom"))), "")
        closing = next((b for b in blocks if b.lower().startswith(("sincerely", "regards", "best", "thank you"))), "")
        body = [b for b in blocks if b not in (salutation, closing)]
        return CoverLetterData(salutation=salutation, paragraphs=body, closing=closing)

    def improve_cover_letter_structured(
        self, cover_letter: CoverLetter, *, instruction: str = "", job: Optional[JobPosting] = None,
        focus_points: Optional[list[str]] = None,
    ) -> CoverLetterData:
        """Improve a cover letter and return it as the structured template shape. Uses
        ONLY facts present; LLM with a deterministic fallback (the parsed structure).

        ``focus_points`` are the review's specific findings (what the on-screen AI
        summary is built from) so the improvement addresses exactly those points."""
        text = (cover_letter.content or "").strip()
        if not text:
            return CoverLetterData()
        ctx = ""
        if job:
            ctx = f"\nTarget role: {job.title} at {job.company}."
        focus = f" Focus improvements toward: {instruction}." if instruction else ""
        points = _focus_points_block(focus_points)
        try:
            out = self.premium.complete(
                "Improve the cover letter below and return ONLY JSON with " + self._CL_KEYS + ". "
                + _CL_STANDARD + " Always fill the 'salutation' and 'closing'/'signature' keys. Use ONLY "
                "facts already present -- never invent employers, achievements, or metrics." + focus + points + ctx +
                "\n\nCover letter:\n" + text[:3000],
                system="You improve cover letters and output only valid JSON.",
                max_tokens=1400,
            )
            data = json.loads(_extract_json(out))
            parsed = CoverLetterData.model_validate(data)
            if parsed.paragraphs or parsed.salutation:
                return parsed
        except Exception:  # noqa: BLE001
            pass
        return self.structure_cover_letter(cover_letter)

    def revise_cover_letter(
        self, cover_letter: CoverLetter, instruction: str, *, job: Optional[JobPosting] = None
    ) -> CoverLetterRevision:
        instruction = (instruction or "").strip()
        base = (cover_letter.content or "").strip()
        if not instruction:
            raise ValueError("an instruction is required (e.g. 'make it warmer')")
        if not base:
            raise ValueError("this cover letter has no text to revise")
        prompt = (
            f"Instruction: {instruction}\n"
            + (f"Target role: {job.title} at {job.company}\n" if job else "")
            + f"\nCurrent cover letter:\n{base[:6000]}\n\nRewrite it accordingly."
        )
        try:
            # Generous budget so a reasoning model (Opus) can't exhaust the output on
            # internal thinking and truncate the letter before its sign-off.
            preview = self.premium.complete(prompt, system=_CL_REVISE_SYSTEM, max_tokens=2000).strip()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("revision service is unavailable right now") from exc
        return CoverLetterRevision(
            cover_letter_id=cover_letter.id, instruction=instruction, preview=preview or base
        )

"""Parse a salary range out of a natural-language job-search phrase.

"search for IT director jobs with $150k+", "roles paying 120-160k", "under $90/hr",
"at least $130,000 a year" → an annual ``{salary_min, salary_max}`` the job-search run can
filter on, plus the exact ``matched`` substring so the caller can strip it from the query.

Deliberately conservative: a number is read as pay only when it carries a ``$``, a
``k``/``m`` suffix, an explicit comparator (over/under/between/…), or a pay word
(salary/pay/comp/hour/year) nearby — so "top 500 companies" or "last 30 days" never
registers as a salary. Hourly figures are annualized at 2080 h/yr.
"""

from __future__ import annotations

import re
from typing import Optional

_HOURS_PER_YEAR = 2080

#: a currency amount: optional $, digits with optional thousands commas or decimal, optional k/m
_AMT = r"\$?\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?([kKmM])?"
_HOURLY_CUE = re.compile(r"(?:/\s?hr|/\s?hour|per\s+hour|an\s+hour|hourly)", re.I)

_MIN_WORDS = r"(?:over|above|at\s+least|minimum(?:\s+of)?|min|starting\s+at|start\s+at|north\s+of|more\s+than|upwards?\s+of|no\s+less\s+than|from)"
_MAX_WORDS = r"(?:under|below|up\s+to|at\s+most|maximum(?:\s+of)?|max|no\s+more\s+than|less\s+than)"
_PAY_WORD = r"(?:salary|salaries|pay(?:ing|s)?|compensation|comp\b|wage|/\s?yr|per\s+year|a\s+year|/\s?hr|/\s?hour|per\s+hour|an\s+hour|hourly)"

# range: "between 120k and 160k", "120-160k", "$120k to $160k", "$120,000 – $160,000"
_RANGE_RE = re.compile(
    rf"(?:between\s+)?{_AMT}\s*(?:-|–|—|to|and)\s*{_AMT}", re.I)
_MIN_RE = re.compile(rf"{_MIN_WORDS}\s+{_AMT}", re.I)
# trailing comparator: "150k+", "$150k or more", "120k and up", "150k plus"
_MIN_TRAIL_RE = re.compile(rf"{_AMT}\s*(?:\+|plus|or\s+(?:more|above|higher|up)|and\s+up|and\s+above)", re.I)
_MAX_RE = re.compile(rf"{_MAX_WORDS}\s+{_AMT}", re.I)
# a single pay figure that carries its own cue ($/k/pay word) → read as a floor
_SINGLE_RE = re.compile(
    rf"(?:{_PAY_WORD}\s+(?:of\s+)?)?{_AMT}(?:\s*(?:{_PAY_WORD}))?", re.I)


def _to_annual(num: str, suffix: str, hourly: bool) -> Optional[int]:
    try:
        v = float(num.replace(",", ""))
    except ValueError:
        return None
    suf = (suffix or "").lower()
    if suf == "k":
        v *= 1_000
    elif suf == "m":
        v *= 1_000_000
    if hourly:
        v *= _HOURS_PER_YEAR
    elif not suf and "," not in num and v < 1_000:
        # a bare annual figure ("150", "90") is spoken in thousands
        v *= 1_000
    return int(round(v))


def _carries_cue(fragment: str) -> bool:
    """True when a bare number fragment is unambiguously money ($, k/m, or a pay word)."""
    return bool(re.search(r"[\$kKmM]", fragment) or re.search(_PAY_WORD, fragment, re.I))


def _is_hourly(text: str, m: "re.Match") -> bool:
    """The hourly unit ("/hr", "an hour") usually trails the number just outside the captured
    group, so look a few chars past the match rather than only inside it."""
    return bool(_HOURLY_CUE.search(text[m.start():m.end() + 10]))


def parse_salary_range(text: str) -> Optional[dict]:
    """Return ``{"salary_min": int|None, "salary_max": int|None, "matched": str}`` or None.

    ``salary_min``/``salary_max`` are annual USD. ``matched`` is the exact source substring
    so the caller can strip it from the search query."""
    if not text:
        return None

    # 1. an explicit range wins (so "120-160k" isn't read as a lone "120")
    m = _RANGE_RE.search(text)
    if m:
        frag = m.group(0)
        if _carries_cue(frag):
            hourly = _is_hourly(text, m)
            lo = _to_annual(m.group(1), m.group(2), hourly)
            hi = _to_annual(m.group(3), m.group(4), hourly)
            if lo is not None and hi is not None:
                if lo > hi:
                    lo, hi = hi, lo
                return {"salary_min": lo, "salary_max": hi, "matched": frag}

    # 2. a bounded maximum ("under $90k", "up to 120k")
    m = _MAX_RE.search(text)
    if m:
        frag = m.group(0)
        hourly = _is_hourly(text, m)
        hi = _to_annual(m.group(1), m.group(2), hourly)
        if hi is not None:
            return {"salary_min": None, "salary_max": hi, "matched": frag}

    # 3. a floor, worded ("over $150k", "at least 130k") or trailing ("150k+", "120k and up")
    for rx in (_MIN_RE, _MIN_TRAIL_RE):
        m = rx.search(text)
        if m:
            frag = m.group(0)
            hourly = _is_hourly(text, m)
            lo = _to_annual(m.group(1), m.group(2), hourly)
            if lo is not None:
                return {"salary_min": lo, "salary_max": None, "matched": frag}

    # 4. the first single figure that carries its own money cue → treat as a floor
    for m in _SINGLE_RE.finditer(text):
        if not _carries_cue(m.group(0)):
            continue
        hourly = _is_hourly(text, m)
        lo = _to_annual(m.group(1), m.group(2), hourly)
        if lo is not None:
            return {"salary_min": lo, "salary_max": None, "matched": m.group(0)}

    return None


def salary_matches(salary_range, want_min: Optional[int], want_max: Optional[int]) -> Optional[bool]:
    """Does a posting's ``SalaryRange`` satisfy the requested floor/ceiling?

    Returns True / False, or None when the posting lists no salary (so the caller can decide
    whether to keep unknown-salary postings rather than silently dropping them). A posting
    satisfies the request when its band OVERLAPS the wanted band: its max is at or above the
    wanted floor, and its min is at or below the wanted ceiling. Posting salaries are stored
    annual (``SalaryRange.minimum``/``maximum``)."""
    if salary_range is None:
        return None
    lo = getattr(salary_range, "minimum", None)
    hi = getattr(salary_range, "maximum", None)
    # a one-sided posting band: treat the missing end as open
    post_lo = lo if lo is not None else hi
    post_hi = hi if hi is not None else lo
    if post_lo is None and post_hi is None:
        return None
    if want_min is not None and post_hi is not None and post_hi < want_min:
        return False
    if want_max is not None and post_lo is not None and post_lo > want_max:
        return False
    return True

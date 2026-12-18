"""Phase-2 ingest pipeline — build the reputation seed from public GPTW / Fortune lists.

The shipped ``data/reputation_seed.json`` is a small CURATED sample. This module turns it into a
maintainable, re-runnable ingest so an operator can grow it from the real public lists without
hand-editing JSON — and without scraping anything paywalled (the Great Place to Work Certified
directory and the Fortune Best Workplaces lists are public; Glassdoor/Indeed are not and are
never touched here).

Design — file-in, seed-out, every entry source-cited:

* **Primary inputs** an operator actually maintains: a downloaded list as **CSV** or **JSON**
  (``company, list, kind, source, year``). These are reliable and diff-able.
* **Best-effort HTML adapter**: a saved public list page is parsed for a schema.org
  **JSON-LD ``ItemList``** (the stable, structured way ranked lists are published) — far less
  brittle than CSS scraping. If a page has no ItemList, nothing is extracted (no guessing).
* **Merge, dedup, validate**: rows missing a company name OR a source url are dropped (the
  grounding rule — no uncited recognition ships). A company may carry several recognitions
  (on several lists); duplicates (same kind+list) collapse. The existing seed is merged, not
  clobbered, unless ``--replace`` is passed.

CLI::

    python -m jobsearch.engines.verification.reputation_ingest \
        --from-csv fortune_100_best_2025.csv \
        --from-html gptw_certified_page.html --html-kind gptw_certified \
        --html-list "Great Place to Work-Certified" \
        --html-source https://www.greatplacetowork.com/certified-company \
        --out src/jobsearch/data/reputation_seed.json --merge
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from pathlib import Path
from typing import Iterable, Optional

from jobsearch.models.company import company_slug

#: Recognition kinds we record. A row's kind is normalized to one of these; unknown → inferred
#: from the list name ("certif" → certified, else the Fortune/Best list).
_KINDS = {"fortune_best", "gptw_certified"}
_KIND_ALIASES = {
    "fortune": "fortune_best", "fortune_best": "fortune_best", "best": "fortune_best",
    "best_workplaces": "fortune_best", "100best": "fortune_best",
    "gptw": "gptw_certified", "certified": "gptw_certified", "gptw_certified": "gptw_certified",
    "certification": "gptw_certified",
}


def _infer_kind(kind: str, list_name: str) -> str:
    k = (kind or "").strip().lower().replace(" ", "_").replace("-", "_")
    if k in _KIND_ALIASES:
        return _KIND_ALIASES[k]
    if re.search(r"certif", (list_name or ""), re.I):
        return "gptw_certified"
    return "fortune_best"


def _first(d: dict, *keys: str) -> str:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def normalize_record(
    raw: dict, *, default_kind: str = "", default_list: str = "", default_source: str = "",
) -> Optional[dict]:
    """One raw input row → a validated recognition dict, or None if unusable.

    Accepts loose key names (company/name/employer, list/award, kind/recognition, source/url,
    year). A row with no company name OR no source url is dropped (nothing uncited ships)."""
    name = _first(raw, "name", "company", "employer", "company_name", "organization")
    source = _first(raw, "source", "url", "source_url", "link") or default_source
    if not name or not source:
        return None
    list_name = _first(raw, "list", "award", "recognition_list", "list_name") or default_list
    kind = _infer_kind(_first(raw, "kind", "recognition", "type") or default_kind, list_name)
    year = _first(raw, "year", "edition")
    rec = {"slug": company_slug(name), "name": name, "kind": kind,
           "list": list_name or ("Great Place to Work-Certified" if kind == "gptw_certified"
                                  else "Fortune Best Companies to Work For"),
           "source": source}
    if year:
        rec["year"] = year
    if not rec["slug"]:
        return None
    return rec


def normalize_records(rows: Iterable[dict], **defaults) -> list[dict]:
    out = []
    for r in rows:
        rec = normalize_record(r, **defaults)
        if rec is not None:
            out.append(rec)
    return out


# --- input loaders ----------------------------------------------------------

def load_csv(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def load_json(text: str) -> list[dict]:
    """Accept a bare list of rows, or an object with a ``companies``/``rows``/``data`` list."""
    data = json.loads(text)
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("companies", "rows", "data", "items"):
            v = data.get(key)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
    return []


def extract_jsonld_itemlist(html: str) -> list[str]:
    """Best-effort: pull company names from any schema.org JSON-LD ``ItemList`` in a saved page.

    This is the stable, structured way ranked lists are published; we deliberately do NOT scrape
    arbitrary markup. A page without an ItemList yields [] (no guessing)."""
    names: list[str] = []
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                         html, re.I | re.S):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:  # noqa: BLE001
            continue
        for block in (data if isinstance(data, list) else [data]):
            if not isinstance(block, dict):
                continue
            graph = block.get("@graph") if isinstance(block.get("@graph"), list) else [block]
            for node in graph:
                if not isinstance(node, dict) or node.get("@type") != "ItemList":
                    continue
                for el in node.get("itemListElement", []) or []:
                    if not isinstance(el, dict):
                        continue
                    item = el.get("item") if isinstance(el.get("item"), dict) else el
                    nm = item.get("name") if isinstance(item, dict) else None
                    if isinstance(nm, str) and nm.strip():
                        names.append(nm.strip())
    # de-dup preserving order
    seen, out = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


# --- merge + build ----------------------------------------------------------

def _seed_companies(seed: dict) -> list[dict]:
    return seed.get("companies", []) if isinstance(seed, dict) else []


def merge(records: list[dict], *, existing: Optional[dict] = None) -> dict:
    """Group recognition records into the seed's per-company shape, merging an existing seed.

    One company (by slug) holds a deduped ``recognitions`` list (dedup key: kind+list). Existing
    recognitions are preserved; the richest name (longest non-empty) wins for display."""
    by_slug: dict[str, dict] = {}

    def ingest_company(slug: str, name: str, recs: list[dict]) -> None:
        entry = by_slug.setdefault(slug, {"slug": slug, "name": name, "recognitions": []})
        if name and len(name) > len(entry.get("name", "")):
            entry["name"] = name
        seen = {(r.get("kind"), r.get("list")) for r in entry["recognitions"]}
        for r in recs:
            key = (r.get("kind"), r.get("list"))
            if key not in seen and (r.get("kind") or r.get("list")):
                entry["recognitions"].append(r)
                seen.add(key)

    # seed existing first so new records merge on top
    for row in _seed_companies(existing or {}):
        slug = str(row.get("slug") or company_slug(row.get("name", "")))
        if not slug:
            continue
        recs = row.get("recognitions")
        if not (isinstance(recs, list) and recs):  # upgrade a flat v1 row
            recs = [{"kind": row.get("recognition", ""), "list": row.get("list", ""),
                     "source": row.get("source", "")}] if (row.get("recognition") or row.get("list")) else []
        ingest_company(slug, str(row.get("name", "")),
                       [{k: v for k, v in r.items() if k != "slug"} for r in recs])

    for rec in records:
        ingest_company(rec["slug"], rec.get("name", ""),
                       [{k: v for k, v in rec.items() if k not in ("slug", "name")}])

    companies = sorted((e for e in by_slug.values() if e["recognitions"]),
                       key=lambda e: e["slug"])
    return companies


def build_seed(records: list[dict], *, existing: Optional[dict] = None,
               seed_version: str = "") -> dict:
    from datetime import date

    companies = merge(records, existing=existing)
    meta = dict((existing or {}).get("_meta", {})) if isinstance(existing, dict) else {}
    meta.setdefault("about", (
        "Phase-2 Jobully Protect — free 'good place to work' POSITIVE signals (Great Place to "
        "Work Certification + Fortune Best Workplaces). Built by reputation_ingest from public "
        "lists; every recognition cites a public source. Absence = not found, never 'bad'."))
    meta["seed_version"] = seed_version or date.today().isoformat()
    meta["company_count"] = len(companies)
    return {"_meta": meta, "companies": companies}


def write_seed(path: str | Path, seed: dict) -> None:
    Path(path).write_text(json.dumps(seed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_seed(path: str | Path) -> Optional[dict]:
    p = Path(path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


# --- CLI --------------------------------------------------------------------

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m jobsearch.engines.verification.reputation_ingest",
        description="Build the reputation seed from public GPTW/Fortune lists (CSV/JSON/HTML).")
    ap.add_argument("--from-csv", action="append", default=[], metavar="FILE",
                    help="CSV with columns like company,list,kind,source,year (repeatable)")
    ap.add_argument("--from-json", action="append", default=[], metavar="FILE",
                    help="JSON list of rows, or {companies:[...]} (repeatable)")
    ap.add_argument("--from-html", action="append", default=[], metavar="FILE",
                    help="a SAVED public list page; its JSON-LD ItemList is parsed (repeatable)")
    ap.add_argument("--html-kind", default="", help="kind for --from-html rows (e.g. fortune_best)")
    ap.add_argument("--html-list", default="", help="list name for --from-html rows")
    ap.add_argument("--html-source", default="", help="source url for --from-html rows (required for HTML)")
    ap.add_argument("--kind", default="", help="default kind for rows that omit one")
    ap.add_argument("--list", dest="list_name", default="", help="default list name for rows that omit one")
    ap.add_argument("--source", default="", help="default source url for rows that omit one")
    ap.add_argument("--out", required=True, help="seed JSON path to write")
    ap.add_argument("--merge", action="store_true", help="merge into the existing --out seed (default: replace)")
    ap.add_argument("--replace", action="store_true", help="ignore any existing seed at --out")
    ap.add_argument("--dry-run", action="store_true", help="print a summary; don't write")
    args = ap.parse_args(argv)

    records: list[dict] = []
    for f in args.from_csv:
        records += normalize_records(load_csv(Path(f).read_text(encoding="utf-8")),
                                     default_kind=args.kind, default_list=args.list_name,
                                     default_source=args.source)
    for f in args.from_json:
        records += normalize_records(load_json(Path(f).read_text(encoding="utf-8")),
                                     default_kind=args.kind, default_list=args.list_name,
                                     default_source=args.source)
    for f in args.from_html:
        names = extract_jsonld_itemlist(Path(f).read_text(encoding="utf-8"))
        rows = [{"name": n, "kind": args.html_kind, "list": args.html_list,
                 "source": args.html_source} for n in names]
        got = normalize_records(rows, default_kind=args.html_kind, default_list=args.html_list,
                                default_source=args.html_source)
        if names and not got:
            print(f"warning: {f}: parsed {len(names)} names but none had a source "
                  f"(pass --html-source)", file=sys.stderr)
        records += got

    existing = None if args.replace else (read_seed(args.out) if args.merge else None)
    seed = build_seed(records, existing=existing)
    n_co = len(seed["companies"])
    n_rec = sum(len(c["recognitions"]) for c in seed["companies"])
    print(f"{len(records)} input records -> {n_co} companies, {n_rec} recognitions"
          f"{' (merged with existing)' if existing else ''}")
    if args.dry_run:
        print("dry-run: not writing")
        return 0
    write_seed(args.out, seed)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))

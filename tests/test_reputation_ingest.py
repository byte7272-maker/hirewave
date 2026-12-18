"""Phase-2 ingest pipeline: build the reputation seed from public GPTW/Fortune lists."""

from __future__ import annotations

import json

from jobsearch.engines.verification import reputation_ingest as ing
from jobsearch.engines.verification import reputation as rep


# --- normalize_record -------------------------------------------------------

def test_normalize_loose_keys_and_kind_inference():
    r = ing.normalize_record({"company": "Cisco", "award": "Fortune 100 Best Companies to Work For",
                              "url": "https://gptw.example/100best", "year": "2025"})
    assert r["slug"] == "cisco" and r["name"] == "Cisco" and r["kind"] == "fortune_best"
    assert r["list"].startswith("Fortune 100 Best") and r["year"] == "2025"
    # "certif" in the list name → gptw_certified when kind is absent
    r2 = ing.normalize_record({"name": "Atlassian", "list": "Great Place to Work-Certified",
                               "source": "https://gptw.example/certified"})
    assert r2["kind"] == "gptw_certified"


def test_normalize_drops_rows_missing_name_or_source():
    assert ing.normalize_record({"list": "x", "source": "https://y"}) is None       # no name
    assert ing.normalize_record({"company": "Acme", "list": "x"}) is None            # no source
    # defaults can supply a shared source
    r = ing.normalize_record({"company": "Acme"}, default_source="https://src", default_kind="gptw")
    assert r and r["kind"] == "gptw_certified"


# --- loaders ----------------------------------------------------------------

def test_load_csv_and_json():
    csv_rows = ing.load_csv("company,list,source\nCisco,Fortune 100 Best,https://s/1\n")
    assert csv_rows[0]["company"] == "Cisco"
    j1 = ing.load_json('[{"name":"Cisco","source":"https://s"}]')
    j2 = ing.load_json('{"companies":[{"name":"Cisco","source":"https://s"}]}')
    assert j1[0]["name"] == "Cisco" and j2[0]["name"] == "Cisco"


def test_extract_jsonld_itemlist():
    html = """
    <html><head>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"ItemList","itemListElement":[
      {"@type":"ListItem","position":1,"item":{"@type":"Organization","name":"Cisco"}},
      {"@type":"ListItem","position":2,"item":{"name":"Hilton"}},
      {"@type":"ListItem","position":3,"name":"Cisco"}
    ]}
    </script></head><body></body></html>
    """
    names = ing.extract_jsonld_itemlist(html)
    assert names == ["Cisco", "Hilton"]              # order preserved, de-duped
    assert ing.extract_jsonld_itemlist("<html><body>no structured data</body></html>") == []


# --- merge / build ----------------------------------------------------------

def test_merge_dedups_and_supports_multiple_recognitions():
    records = [
        {"slug": "cisco", "name": "Cisco", "kind": "fortune_best", "list": "Fortune 100 Best", "source": "https://s/1"},
        {"slug": "cisco", "name": "Cisco", "kind": "fortune_best", "list": "Fortune 100 Best", "source": "https://s/1"},  # dup
        {"slug": "cisco", "name": "Cisco", "kind": "gptw_certified", "list": "GPTW Certified", "source": "https://s/2"},
    ]
    companies = ing.merge(records)
    assert len(companies) == 1
    kinds = {r["kind"] for r in companies[0]["recognitions"]}
    assert kinds == {"fortune_best", "gptw_certified"}   # two distinct, the dup collapsed


def test_merge_upgrades_existing_v1_seed_rows():
    existing = {"companies": [
        {"slug": "adobe", "name": "Adobe", "recognition": "fortune_best",
         "list": "Fortune 100 Best", "source": "https://s/old"}]}
    records = [{"slug": "cisco", "name": "Cisco", "kind": "fortune_best",
                "list": "Fortune 100 Best", "source": "https://s/new"}]
    companies = ing.merge(records, existing=existing)
    slugs = {c["slug"] for c in companies}
    assert slugs == {"adobe", "cisco"}                   # old preserved, new added
    adobe = next(c for c in companies if c["slug"] == "adobe")
    assert adobe["recognitions"][0]["kind"] == "fortune_best"   # v1 flat row upgraded to v2


def test_build_seed_shape_and_count():
    recs = [{"slug": "cisco", "name": "Cisco", "kind": "fortune_best", "list": "L", "source": "https://s"}]
    seed = ing.build_seed(recs)
    assert seed["_meta"]["company_count"] == 1
    assert seed["companies"][0]["recognitions"][0]["source"] == "https://s"


# --- end-to-end: built seed round-trips through recognitions_for -------------

def test_built_seed_is_read_by_recognitions_for():
    recs = [{"slug": "cisco", "name": "Cisco", "kind": "gptw_certified",
             "list": "Great Place to Work-Certified", "source": "https://s/c"}]
    seed = ing.build_seed(recs)
    # inject the built seed into the loader cache (as if it were the shipped file)
    rep.clear_seed_cache()
    rep._seed_cache["by_slug"] = {c["slug"]: c for c in seed["companies"]}
    out = rep.recognitions_for("Cisco")
    assert len(out) == 1 and out[0].kind == "gptw_certified" and out[0].source == "https://s/c"


def test_cli_dry_run_merges_without_writing(tmp_path):
    csv_file = tmp_path / "f.csv"
    csv_file.write_text("company,list,source\nNVIDIA,Fortune 100 Best,https://s/nv\n", encoding="utf-8")
    out = tmp_path / "seed.json"
    rc = ing.main(["--from-csv", str(csv_file), "--out", str(out), "--dry-run"])
    assert rc == 0 and not out.exists()                  # dry-run writes nothing
    rc = ing.main(["--from-csv", str(csv_file), "--out", str(out)])
    assert rc == 0 and out.exists()
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["companies"][0]["slug"] == "nvidia"

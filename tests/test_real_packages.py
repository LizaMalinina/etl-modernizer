"""Regression tests on real, publicly available SSIS packages (see tests/fixtures/real/ATTRIBUTION.md)."""
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from modernizer.assess import WEIGHTS, assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import DTS, lookup_no_match, parse_folder, parse_package

REAL = Path(__file__).resolve().parent / "fixtures" / "real"
FILES = sorted(REAL.rglob("*.dtsx"))


def one(name):
    path = next(p for p in FILES if p.name == name)
    pkg = next(p for p in parse_folder(path.parent) if Path(p.path).name == name)
    return pkg, assess([pkg])


def components(pkg):
    return [c for t in pkg.tasks if t.dataflow for c in t.dataflow.components.values()]


def test_fixtures_are_present():
    assert len(FILES) == 15


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_every_executable_and_component_is_accounted_for(path):
    """Counted straight from the XML, nothing may be missing from the parsed package."""
    root = ET.parse(path).getroot()
    raw_exec = sum(1 for e in root.iter(f"{DTS}Executable") if e is not root)
    raw_comp = sum(1 for _c in root.iter("component"))
    pkg = parse_package(path)
    assert len(pkg.tasks) == raw_exec
    assert len(components(pkg)) == raw_comp


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_nothing_is_unrecognised_and_everything_is_scored(path):
    pkg = next(p for p in parse_folder(path.parent) if Path(p.path).name == path.name)
    result = assess([pkg])
    assert not [t.exec_type for t in pkg.tasks if t.kind == "other"]
    assert not [c.class_id for c in components(pkg) if c.kind == "unknown"]
    assert all(i["kind"] in WEIGHTS for i in result["items"])
    # every component and every non-dataflow task produced at least one scored item
    scored = {(i["task"], i["item"]) for i in result["items"]}
    for t in pkg.tasks:
        if t.dataflow:
            assert all((t.name, c.name) in scored for c in t.dataflow.components.values())
        else:
            assert any(task == t.name for task, _item in scored)


@pytest.mark.parametrize("target", ["duckdb", "fabric"])
def test_whole_fixture_set_runs_as_one_estate(tmp_path, target):
    """Duplicate package and task names across folders must not break generation."""
    pk = parse_folder(REAL)
    assert len({p.name for p in pk}) == len(pk) == 15
    g = Generator(pk, assess(pk), target).run()
    g.write(tmp_path)
    assert g.models and "zzref" not in "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.sql"))


def test_wide_world_importers_daily_etl():
    pkg, r = one("DailyETLMain.dtsx")
    assert len(pkg.tasks) == 94
    assert {c.name: c.scope for c in pkg.connections.values()} == {"WWI_DW_Destination_DB": "project", "WWI_Source_DB": "project"}
    tables = {w.table for w in r["writers"]}
    assert "WideWorldImportersDW.Integration.City_Staging" in tables  # catalog comes from the project connection
    assert not any(t.startswith("unknown.") for t in tables)
    kinds = {i["kind"] for i in r["items"]}
    assert {"source_proc", "expression_task", "sql_exec_proc"} <= kinds
    g = Generator([pkg], r, "duckdb").run()
    city = next(m for m in g.models if m["name"] == "int_city_staging")
    assert city["rank"] == 2  # stored procedure source: manual, never AUTO
    assert any("stored procedure" in n for n in city["notes"])
    body = city["ctes"][0][1]
    assert '"WWI City ID"' in body and "where 1 = 0" in body  # typed placeholder, names with spaces quoted


def test_format_6_package_with_event_handlers():
    pkg, r = one("StgOrderProvenance.dtsx")
    assert pkg.format_version == 6
    flow = next(t for t in pkg.tasks if t.dataflow)
    assert flow.exec_type == "SSIS.Pipeline.3"
    assert sorted(c.kind for c in flow.dataflow.components.values()) == ["convert", "derived", "destination", "source"]
    handlers = {t.event for t in pkg.tasks if t.event}
    assert handlers == {"OnError", "OnPostExecute", "OnWarning"}
    assert sum(1 for t in pkg.tasks if t.event and t.kind == "sql") == 3
    assert any(i["kind"] == "constraint_expression" for i in r["items"])
    assert any("event handler" in i["note"] for i in r["items"])


def test_lookup_no_match_output_is_not_a_plain_left_join(tmp_path):
    pkg, r = one("CascadingLookup.dtsx")
    modes = sorted(lookup_no_match(c) for c in components(pkg) if c.kind == "lookup")
    assert modes == ["ignore", "redirect"]  # Person Lookup redirects, Company Lookup keeps unmatched rows
    g = Generator([pkg], r, "duckdb").run()
    g.write(tmp_path)
    sql = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.sql"))
    assert "inner join" in sql  # match output of a redirecting lookup
    assert " is null" in sql  # no-match output feeds the next lookup


def test_cache_lookup_and_cache_transform_are_flagged():
    pkg, r = one("LookupCache.dtsx")
    kinds = [i["kind"] for i in r["items"]]
    assert "cache_transform" in kinds and "lookup_cache" in kinds
    g = Generator([pkg], r, "duckdb").run()
    assert g.models and all(m["rank"] == 2 for m in g.models if any("cache connection" in n for n in m["notes"]))
    assert any("cache connection" in n for m in g.models for n in m["notes"])


def test_lookup_query_set_by_expression_is_manual():
    pkg, r = one("LookupExpression.dtsx")
    assert any("[SqlCommand]" in k for t in pkg.tasks for k in t.prop_expressions)
    assert any(i["kind"] == "source_dynamic" for i in r["items"])
    g = Generator([pkg], r, "duckdb").run()
    assert any(m["rank"] == 2 and any("set by an expression at run time" in n for n in m["notes"]) for m in g.models)


def test_replace_column_derived_expression_is_not_lost():
    pkg, r = one("StgAddress.dtsx")
    replaced = [n for c in components(pkg) if c.kind == "derived" for n, p in c.in_cols if p.get("FriendlyExpression")]
    assert replaced
    assert any("replaces column(s) in place" in i["note"] for i in r["items"])
    g = Generator([pkg], r, "duckdb").run()
    text = "\n".join(sql for m in g.models for _n, sql in m["ctes"])
    assert all(f" as {name}" in text or f"{name}__replaced" in text for name in replaced)


@pytest.mark.parametrize("name,kind,mode", [
    ("DataProfiling.dtsx", "data_profiling", "review"),
    ("DataMatching.dtsx", "fuzzy_lookup", "manual"),
    ("TermExtractionLookup.dtsx", "term_extraction", "manual"),
    ("TermExtractionLookup.dtsx", "term_lookup", "manual"),
    ("SplitData.dtsx", "sampling", "review"),
    ("DataMining.dtsx", "data_mining_query", "manual"),
    ("RegExValidation.dtsx", "custom_component", "manual"),
    ("SecureFtpTask.dtsx", "custom_task", "manual"),
    ("BDC_Load.dtsx", "execute_process", "manual"),
    ("BDC_Load.dtsx", "source_proc", "manual"),
])
def test_new_types_are_scored(name, kind, mode):
    _pkg, r = one(name)
    hits = [i for i in r["items"] if i["kind"] == kind]
    assert hits and all(i["mode"] == mode and i["points"] > 0 for i in hits)


def test_azure_blob_components_are_file_endpoints():
    pkg, r = one("CopyFiles.dtsx")
    kinds = sorted(c.kind for c in components(pkg))
    assert "file_source" in kinds and "file_destination" in kinds
    assert any(i["mode"] == "ingest" for i in r["items"])


def test_an_export_is_a_model_and_not_a_reject_test():
    """Rows copied to blob storage are an export; only reject files become warn-level tests."""
    pkg, r = one("CopyFiles.dtsx")
    assert any(i["kind"] == "file_export" for i in r["items"]) and not any(i["kind"] == "file_destination" for i in r["items"])
    g = Generator([pkg], r, "duckdb").run()
    assert not g.tests
    export = [m for m in g.models if m["table"].startswith("files.export.")]
    assert len(export) == 1 and export[0]["rank"] >= 1 and any("schedule the export" in n for n in export[0]["notes"])


def test_unreadable_files_are_scored_not_skipped(tmp_path):
    (tmp_path / "broken.dtsx").write_text("<not-closed", encoding="utf-8")
    (tmp_path / "old.dtsx").write_text(
        '<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts"><DTS:Property DTS:Name="PackageFormatVersion">3</DTS:Property></DTS:Executable>',
        encoding="utf-8")
    (tmp_path / "dtd.dtsx").write_text('<!DOCTYPE x [<!ENTITY a "b">]><DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts"/>', encoding="utf-8")
    (tmp_path / "encrypted.dtsx").write_text('<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#"/>', encoding="utf-8")
    pk = parse_folder(tmp_path)
    assert len(pk) == 4 and all(p.tasks[0].kind == "unreadable_package" for p in pk)
    r = assess(pk)
    assert len(r["items"]) == 4 and all(i["mode"] == "manual" and i["points"] > 0 for i in r["items"])
    notes = " ".join(i["note"] for i in r["items"])
    assert "format 3" in notes and "document type declarations" in notes and "encrypted" in notes
    Generator(pk, r, "duckdb").run().write(tmp_path / "out")  # must not raise

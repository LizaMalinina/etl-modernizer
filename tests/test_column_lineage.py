"""Column-level lineage from the lineage ids in real packages (tests/fixtures/real)."""
from pathlib import Path

import pytest

from modernizer import collineage
from modernizer.cli import main
from modernizer.dtsx import parse_folder

ROOT = Path(__file__).resolve().parents[1]
REAL = ROOT / "tests" / "fixtures" / "real"


@pytest.fixture(scope="module")
def rows():
    return collineage.column_lineage(parse_folder(REAL))


def pick(rows, package, column, table_suffix=""):
    return next(r for r in rows if r["package"] == package and r["target_column"] == column and r["target_table"].endswith(table_suffix))


def test_every_mapped_destination_column_has_a_row(rows):
    """Nothing is skipped: the number of rows equals the number of mapped destination columns in the packages."""
    expected = 0
    for pkg in parse_folder(REAL):
        for t in pkg.tasks:
            for c in (t.dataflow.components.values() if t.dataflow else []):
                if c.kind in ("destination", "file_destination"):
                    expected += len(c.in_lineage) or 1
    flow_rows = [r for r in rows if r["kind"] != "sql"]
    assert len(flow_rows) == expected == 269
    assert all(r["kind"] in ("copied", "renamed", "derived", "constant", "procedure", "partial", "unresolved") for r in rows)
    assert all(r["note"] for r in rows if r["kind"] in ("partial", "unresolved"))  # an unresolved column says why


def test_copied_converted_and_constant_columns(rows):
    assert pick(rows, "StgAddress", "AddressID")["sources"] == ["AdventureWorksLTDW2012.SalesLT.Address.AddressID"]
    assert pick(rows, "StgAddress", "AddressID")["kind"] == "copied"
    city = pick(rows, "StgAddress", "City")  # goes through a data conversion
    assert city["kind"] == "derived" and city["sources"] == ["AdventureWorksLTDW2012.SalesLT.Address.City"] and city["via"] == ["dcnv_Unicode_Strings"]
    load_id = pick(rows, "StgAddress", "LoadExecutionId")  # an SSIS variable, not a column
    assert load_id["kind"] == "constant" and load_id["sources"] == []


def test_a_column_replaced_in_place_names_the_component_that_replaced_it(rows):
    postal = pick(rows, "StgAddress", "PostalCode")
    assert "der_LoadExecutionId_PostalCode" in postal["via"] and postal["sources"] == ["AdventureWorksLTDW2012.SalesLT.Address.PostalCode"]


def test_lookups_and_a_union_combine_their_reference_columns(rows):
    entity = pick(rows, "CascadingLookup", "BusinessEntityID")
    assert [s.split(".", 1)[1] for s in entity["sources"]] == ["Person.Person.BusinessEntityID", "Purchasing.Vendor.BusinessEntityID"]
    assert entity["kind"] == "derived" and entity["via"] == ["Person Lookup", "Company Lookup"]
    assert pick(rows, "CascadingLookup", "ClientName")["sources"] == ["files.landing.cmgr_source_file.ClientName"]


def test_a_stored_procedure_source_ends_at_the_procedure(rows):
    city = pick(rows, "DailyETLMain", "WWI City ID", "City_Staging")
    assert city["kind"] == "procedure" and city["sources"] == ["procedure integration.getcityupdates.WWI City ID"]


def test_what_cannot_be_followed_names_the_component(rows):
    notes = " | ".join(r["note"] for r in rows if r["note"])
    for expected in ("reads a cache connection", "computed by fuzzy lookup", "computed by term extraction", "computed by term lookup"):
        assert expected in notes, expected


def test_summary_and_impact(rows):
    s = collineage.summary(rows)
    assert s["columns"] == len(rows) and s["columns"] == sum(v for k, v in s.items() if k != "columns")
    assert s["traced_to_source_columns"] > 100 and s["ends_at_procedure"] > 100
    hits = collineage.impact(rows, "adventureworksltdw2012.saleslt.address.city")
    assert hits == [("AdventureWorksLTDW2012.Staging.StgAddress", "City")]


def test_insert_select_statements_are_traced_too():
    rows = collineage.column_lineage(parse_folder(ROOT / "samples" / "ssis"))
    product = {r["target_column"]: r for r in rows if r["target_table"] == "DWH.dw.DimProduct"}
    assert product["ProductCode"]["sources"] == ["DWH.stg.Product.Code"] and product["ProductCode"]["kind"] == "renamed"
    assert product["Category"]["sources"] and product["Category"]["kind"] in ("derived", "renamed")  # traced by position, it has no alias
    merge = next(r for r in rows if r["target_table"] == "DWH.mart.SalesDaily")
    assert merge["kind"] == "unresolved" and "MERGE" in merge["note"]
    # the synthetic data flows record no column mapping, and say so instead of being left out
    assert any(r["target_column"] == "*" and "records no column mapping" in r["note"] for r in rows)


def test_query_columns_are_tied_to_tables_only_when_that_is_certain():
    assert collineage.query_column_sources("select a.x, b.y as z from dbo.A a join dbo.B b on a.id = b.id", "z", "DB") == (["DB.dbo.B.y"], "")
    assert collineage.query_column_sources("select * from dbo.A", "x", "DB") == (["DB.dbo.A.x"], "")
    found, note = collineage.query_column_sources("select * from dbo.A a join dbo.B b on a.id = b.id", "x", "DB")
    assert found == [] and "could not be tied" in note
    found, _ = collineage.query_column_sources("with c as (select id, amount * 2 as dbl from dbo.A) select dbl from c", "dbl", "DB")
    assert found == ["DB.dbo.A.amount"]


def test_assess_writes_the_file_and_the_impact_command_reads_packages(tmp_path, capsys):
    main(["assess", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "--out", str(tmp_path), "--target", "duckdb"])
    out = capsys.readouterr().out
    assert "column lineage:" in out and (tmp_path / "column_lineage.csv").read_text(encoding="utf-8").startswith("package,task,target_table,target_column,kind")
    main(["column-impact", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "AdventureWorksLTDW2012.SalesLT.Address.City"])
    assert "target column(s) depend on" in capsys.readouterr().out

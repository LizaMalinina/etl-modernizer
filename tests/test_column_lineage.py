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
    assert all(r["kind"] in ("copied", "renamed", "derived", "constant", "procedure", "uncertain", "partial", "unresolved") for r in rows)
    assert all(r["note"] for r in rows if r["kind"] in ("uncertain", "partial", "unresolved"))  # anything short of certain says why
    # a candidate is never also reported as a certain source, and only "uncertain" rows carry candidates
    assert all(not set(r["sources"]) & set(r["possible_sources"]) for r in rows)
    assert all(bool(r["possible_sources"]) == (r["kind"] == "uncertain") for r in rows)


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


def test_columns_computed_by_opaque_components_list_candidates_not_facts(rows):
    """A text mining or fuzzy component computes columns in code the package does not show. What it reads is known."""
    uncertain = [r for r in rows if r["kind"] == "uncertain"]
    assert uncertain and all("verify manually" in r["note"] and not r["sources"] or r["possible_sources"] for r in uncertain)
    notes = " | ".join(r["note"] for r in uncertain)
    for expected in ("computed by term extraction", "computed by term lookup"):
        assert expected in notes, expected
    term = next(r for r in uncertain if "term extraction" in r["note"])
    assert term["sources"] == [] and term["possible_sources"]  # candidates only, nothing claimed as certain


def test_a_cache_lookup_is_followed_to_the_flow_that_fills_the_cache(rows):
    entity = pick(rows, "LookupCache", "BusinessEntityID")
    assert entity["kind"] in ("derived", "uncertain") and "Person Lookup" in entity["via"] and "Person Cache" in entity["via"]
    assert entity["sources"] or entity["possible_sources"]


def test_fuzzy_lookup_reference_columns_come_from_the_reference_table(rows):
    copied = [r for r in rows if r["package"] == "DataMatching" and any("CustomersClean" in s for s in r["sources"])]
    assert copied and all("FuzzyMatches" in r["via"] for r in copied)


def test_summary_and_impact(rows):
    s = collineage.summary(rows)
    assert s["columns"] == len(rows) and s["columns"] == sum(v for k, v in s.items() if k != "columns")
    assert s["traced_to_source_columns"] > 100 and s["ends_at_procedure"] > 100 and s["needs_verification"] > 0
    certain, possible = collineage.impact(rows, "adventureworksltdw2012.saleslt.address.city")
    assert certain == [("AdventureWorksLTDW2012.Staging.StgAddress", "City")] and possible == []
    candidate = next(r for r in rows if r["kind"] == "uncertain")["possible_sources"][0]
    certain, possible = collineage.impact(rows, candidate)
    assert possible and not set(certain) & set(possible)  # a possible dependency is reported apart from the certain ones


def test_insert_select_statements_are_traced_too():
    rows = collineage.column_lineage(parse_folder(ROOT / "samples" / "ssis"))
    product = {r["target_column"]: r for r in rows if r["target_table"] == "DWH.dw.DimProduct"}
    assert product["ProductCode"]["sources"] == ["DWH.stg.Product.Code"] and product["ProductCode"]["kind"] == "renamed"
    assert product["Category"]["sources"] and product["Category"]["kind"] in ("derived", "renamed")  # traced by position, it has no alias
    daily = {r["target_column"]: r for r in rows if r["target_table"] == "DWH.mart.SalesDaily"}  # loaded by a MERGE statement
    assert daily["Qty"]["sources"] == ["DWH.dw.FactSales.Qty"] and daily["Qty"]["kind"] == "derived"
    assert daily["OrderDateKey"]["sources"] == ["DWH.dw.FactSales.OrderDateKey"]
    # the synthetic data flows record no column mapping, and say so instead of being left out
    assert any(r["target_column"] == "*" and "records no column mapping" in r["note"] for r in rows)


def test_query_columns_are_tied_to_tables_only_when_that_is_certain():
    assert collineage.query_column_sources("select a.x, b.y as z from dbo.A a join dbo.B b on a.id = b.id", "z", "DB") == (["DB.dbo.B.y"], [], "")
    assert collineage.query_column_sources("select * from dbo.A", "x", "DB") == (["DB.dbo.A.x"], [], "")
    # the query reads two tables and does not say which one x belongs to: both are candidates, neither is a fact
    found, possible, note = collineage.query_column_sources("select * from dbo.A a join dbo.B b on a.id = b.id", "x", "DB")
    assert found == [] and possible == ["DB.dbo.A.x", "DB.dbo.B.x"] and "verify manually" in note
    found, possible, _ = collineage.query_column_sources("with c as (select id, amount * 2 as dbl from dbo.A) select dbl from c", "dbl", "DB")
    assert found == ["DB.dbo.A.amount"] and possible == []


def test_merge_statements_are_traced_through_their_branches():
    from modernizer.dtsx import Package, Task, Connection
    sql = """MERGE dw.Target AS t USING (SELECT k, a, b FROM stg.Src) AS s ON t.k = s.k
             WHEN MATCHED THEN UPDATE SET t.total = s.a + s.b, t.label = 'x'
             WHEN NOT MATCHED THEN INSERT (k, total, label) VALUES (s.k, s.a, 'new');"""
    pkg = Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Merge", "sql", "", sql=sql, connection="DWH")], [])
    rows = {r["target_column"]: r for r in collineage.column_lineage([pkg])}
    assert rows["total"]["sources"] == ["DWH.stg.Src.a", "DWH.stg.Src.b"] and rows["total"]["kind"] == "derived"
    assert rows["k"]["sources"] == ["DWH.stg.Src.k"] and rows["k"]["kind"] == "copied"
    assert rows["label"]["kind"] == "constant" and rows["label"]["sources"] == []


def test_the_same_packages_always_give_the_same_file(tmp_path):
    """Deterministic: two runs over the same input write identical bytes."""
    for name in ("a.csv", "b.csv"):
        collineage.write_csv(collineage.column_lineage(parse_folder(REAL)), tmp_path / name)
    assert (tmp_path / "a.csv").read_bytes() == (tmp_path / "b.csv").read_bytes()


def test_assess_writes_the_file_and_the_impact_command_reads_packages(tmp_path, capsys):
    main(["assess", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "--out", str(tmp_path), "--target", "duckdb"])
    out = capsys.readouterr().out
    assert "column lineage:" in out and (tmp_path / "column_lineage.csv").read_text(encoding="utf-8").startswith("package,task,target_table,target_column,kind")
    main(["column-impact", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "AdventureWorksLTDW2012.SalesLT.Address.City"])
    assert "target column(s) depend on" in capsys.readouterr().out

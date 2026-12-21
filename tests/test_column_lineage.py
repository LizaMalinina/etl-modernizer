"""Column-level lineage: real packages (tests/fixtures/real), then small flows and statements built by hand."""
import itertools
from pathlib import Path

import pytest

from modernizer import collineage
from modernizer.cli import main
from modernizer.dtsx import (
    Component,
    Connection,
    DataFlow,
    Output,
    Package,
    Task,
    parse_folder,
)

ROOT = Path(__file__).resolve().parents[1]
REAL = ROOT / "tests" / "fixtures" / "real"


@pytest.fixture(scope="module")
def rows():
    return collineage.column_lineage(parse_folder(REAL))


def pick(rows, package, column, table_suffix=""):
    return next(r for r in rows if r["package"] == package and r["target_column"] == column and r["target_table"].endswith(table_suffix))


KINDS = {"copied", "renamed", "derived", "constant", "generated", "procedure", "uncertain", "partial", "unresolved"}


def test_every_mapped_destination_column_has_a_row(rows):
    """Nothing is skipped: one row per destination input column that is mapped to a table column."""
    mapped = 0
    for pkg in parse_folder(REAL):
        for t in pkg.tasks:
            for c in (t.dataflow.components.values() if t.dataflow else []):
                if c.kind in ("destination", "file_destination"):
                    mapped += sum(bool(props["externalColumn"]) for _r, _n, _l, props in c.in_lineage)
    assert len(rows) == mapped == 269
    assert {r["kind"] for r in rows} <= KINDS


def test_rows_never_claim_more_than_they_know(rows):
    for r in rows:
        assert not set(r["sources"]) & set(r["possible_sources"])  # a candidate is never also a certain source
        assert bool(r["possible_sources"]) == (r["kind"] == "uncertain")  # only "uncertain" rows carry candidates
        assert r["note"] or r["kind"] not in ("uncertain", "partial", "unresolved")  # anything short of certain says why
        assert bool(r["value"]) or r["kind"] not in ("constant", "generated")  # a value made from no column is shown
        assert r["sources"] or r["kind"] not in ("copied", "renamed", "derived", "procedure")


def test_copied_converted_and_constant_columns(rows):
    assert pick(rows, "StgAddress", "AddressID")["sources"] == ["AdventureWorksLTDW2012.SalesLT.Address.AddressID"]
    assert pick(rows, "StgAddress", "AddressID")["kind"] == "copied"
    city = pick(rows, "StgAddress", "City")  # goes through a data conversion
    assert city["kind"] == "derived" and city["sources"] == ["AdventureWorksLTDW2012.SalesLT.Address.City"] and city["via"] == ["dcnv_Unicode_Strings"]
    load_id = pick(rows, "StgAddress", "LoadExecutionId")  # an SSIS variable: made from no column, and not a literal
    assert load_id["kind"] == "generated" and load_id["sources"] == [] and load_id["value"] == "@[$Package::LoadExecutionId]"
    split = pick(rows, "SplitData", "TrainTest")  # a literal in a derived column
    assert split["kind"] == "constant" and split["value"] in ("1", "2")


def test_a_literal_in_a_lookup_query_is_a_constant_not_a_table_column(rows):
    """The lookups select CAST(1 AS BIT) AS IsPerson: the table has no such column to copy."""
    for package in ("CascadingLookup", "LookupCache"):
        is_person = pick(rows, package, "IsPerson")
        assert is_person["kind"] == "constant" and is_person["sources"] == [] and is_person["value"] == "CAST(1 AS BIT); CAST(0 AS BIT)"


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
    """A text mining component computes columns in code the package does not show. What it reads is known."""
    uncertain = [r for r in rows if r["kind"] == "uncertain"]
    assert len(uncertain) == 4 and all("verify manually" in r["note"] and r["sources"] == [] and r["possible_sources"] for r in uncertain)
    notes = " | ".join(r["note"] for r in uncertain)
    assert "computed by term extraction" in notes and "computed by term lookup" in notes
    looked_up = next(r for r in uncertain if "term lookup" in r["note"])
    assert any(s.endswith(".dbo.Terms.Term") for s in looked_up["possible_sources"])  # its reference table is a candidate too


def test_a_cache_lookup_is_followed_to_the_flow_that_fills_the_cache(rows):
    entity = pick(rows, "LookupCache", "BusinessEntityID")
    assert entity["kind"] == "derived" and entity["via"] == ["Person Lookup", "Person Cache", "Company Lookup"]
    assert [s.split(".", 1)[1] for s in entity["sources"]] == ["Person.Person.BusinessEntityID", "Purchasing.Vendor.BusinessEntityID"]


def test_fuzzy_lookup_reference_columns_come_from_the_reference_table(rows):
    clean = {r["component"]: r for r in rows if r["package"] == "DataMatching" and r["target_column"] == "CleanCustomerKey"}
    assert all(r["sources"] == ["DQS_STAGING_DATA.dbo.CustomersClean.CustomerKey"] and r["kind"] == "derived" for r in clean.values())
    assert clean["CustomersDirtyMatch"]["via"] == ["ExactMatches"]  # found by the exact lookup alone
    assert clean["FuzzyMatchingResults"]["via"] == ["ExactMatches", "FuzzyMatches"]  # the fuzzy lookup's reference table is the same


def test_summary_and_impact(rows):
    s = collineage.summary(rows)
    assert s["columns"] == len(rows) and s["columns"] == sum(v for k, v in s.items() if k != "columns")
    assert s["traced_to_source_columns"] > 100 and s["ends_at_procedure"] > 100 and s["needs_verification"] > 0
    certain, possible = collineage.impact(rows, "adventureworksltdw2012.saleslt.address.city")
    assert certain == [("AdventureWorksLTDW2012.Staging.StgAddress", "City")] and possible == []
    assert collineage.impact(rows, "saleslt.address.city")[0] == certain  # the catalog may be left out
    candidate = next(r for r in rows if r["kind"] == "uncertain")["possible_sources"][0]
    certain, possible = collineage.impact(rows, candidate)
    assert possible and not set(certain) & set(possible)  # a possible dependency is reported apart from the certain ones
    assert collineage.is_known_column(rows, candidate) and not collineage.is_known_column(rows, "no.such.table.column")


def test_impact_follows_tables_that_are_read_again():
    def row(target, column, sources=(), possible=()):
        return {"target_table": target, "target_column": column, "sources": list(sources), "possible_sources": list(possible)}
    rows = [row("DB.stg.A", "x", ["DB.src.S.x"]), row("DB.dw.B", "y", ["DB.stg.A.x"]), row("DB.dw.C", "z", possible=["DB.dw.B.y"]),
            row("DB.dw.D", "w", ["DB.dw.C.z"]), row("DB.dw.E", "*", ["DB.src.S.x"])]
    certain, possible = collineage.impact(rows, "DB.src.S.x")
    assert certain == [("DB.stg.A", "x"), ("DB.dw.B", "y")][::-1] or certain == [("DB.dw.B", "y"), ("DB.stg.A", "x")]
    assert possible == [("DB.dw.C", "z"), ("DB.dw.D", "w")]  # everything behind a possible step is only possible


def test_insert_select_statements_are_traced_too():
    rows = collineage.column_lineage(parse_folder(ROOT / "samples" / "ssis"))
    product = {r["target_column"]: r for r in rows if r["target_table"] == "DWH.dw.DimProduct"}
    assert product["ProductCode"]["sources"] == ["DWH.stg.Product.Code"] and product["ProductCode"]["kind"] == "renamed"
    # ISNULL(c.Name, 'Unknown'): an expression without an alias, traced by its position in the select list
    assert product["Category"]["sources"] == ["DWH.stg.ProductCategory.Name"] and product["Category"]["kind"] == "derived"
    daily = {r["target_column"]: r for r in rows if r["target_table"] == "DWH.mart.SalesDaily"}  # loaded by a MERGE statement
    assert daily["Qty"]["sources"] == ["DWH.dw.FactSales.Qty"] and daily["OrderDateKey"]["sources"] == ["DWH.dw.FactSales.OrderDateKey"]
    # the synthetic data flows record no column mapping, and say so instead of being left out
    assert any(r["target_column"] == "*" and "records no column mapping" in r["note"] for r in rows)


def trace(sql, column):
    found = collineage.query_column_trace(sql, column, "DB")
    return sorted(found.sources), sorted(found.possible), [text for text, _literal in found.values], "; ".join(found.hints + found.notes)


def test_query_columns_are_tied_to_tables_only_when_that_is_certain():
    assert trace("select a.x, b.y as z from dbo.A a join dbo.B b on a.id = b.id", "z")[:2] == (["DB.dbo.B.y"], [])
    assert trace("select * from dbo.A", "x")[:2] == (["DB.dbo.A.x"], [])
    assert trace("select t.* from dbo.A t join dbo.B u on t.id = u.id", "x")[:2] == (["DB.dbo.A.x"], [])
    assert trace("with c as (select id, amount * 2 as dbl from dbo.A) select dbl from c", "dbl")[:2] == (["DB.dbo.A.amount"], [])
    assert trace("select o.Qty from OtherDb.sales.Orders o", "Qty")[0] == ["OtherDb.sales.Orders.Qty"]  # a three-part name wins
    # the query reads two tables and does not say which one x belongs to: both are candidates, neither is a fact
    sources, possible, _values, note = trace("select * from dbo.A a join dbo.B b on a.id = b.id", "x")
    assert sources == [] and possible == ["DB.dbo.A.x", "DB.dbo.B.x"] and "verify manually" in note
    sources, possible, _values, note = trace("select x, y from dbo.A a join dbo.B b on a.id = b.id", "x")
    assert sources == [] and possible == ["DB.dbo.A.x", "DB.dbo.B.x"] and "verify manually" in note


def test_a_query_column_that_reads_no_column_is_a_value_not_a_table_column():
    sql = "select a, 'N' as b, count(*) as c, getdate() as d from dbo.T group by a"
    assert trace(sql, "a")[:2] == (["DB.dbo.T.a"], [])
    assert trace(sql, "b") == ([], [], ["'N'"], "") and trace(sql, "c") == ([], [], ["COUNT(*)"], "")
    assert trace(sql, "d")[:3] == ([], [], ["GETDATE()"])
    assert collineage.query_column_trace(sql, "b", "DB").values == [("'N'", True)]  # a literal; COUNT(*) is not
    assert collineage.query_column_trace(sql, "c", "DB").values == [("COUNT(*)", False)]
    assert trace(sql, "missing")[:3] == ([], [], []) and "could not be found" in trace(sql, "missing")[3]


@pytest.mark.parametrize("sql, column", [
    ("select x from dbo.A a join dbo.B b on a.id = b.id cross apply (select top 1 u.b as z from dbo.U u where u.id = a.id) ca", "z"),
    ("select x from #work", "x"),
    ("select this is not sql", "x"),
])
def test_what_cannot_be_placed_is_unknown_not_guessed(sql, column):
    sources, possible, values, note = trace(sql, column)
    assert sources == [] and possible == [] and values == [] and note


def test_a_table_function_ends_the_trace_like_a_procedure():
    assert trace("select x from dbo.fn_items(1)", "x")[0] == ["function dbo.fn_items.x"]


def sql_rows(sql):
    pkg = Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Statement", "sql", "", sql=sql, connection="DWH")], [])
    return {r["target_column"]: r for r in collineage.column_lineage([pkg])}


def facts(row):
    return row["kind"], row["sources"], row["possible_sources"], row["value"]


def test_insert_select_is_traced_by_position_not_by_name():
    rows = sql_rows("insert into dw.T (a, b) select b, a from stg.S")  # the names are swapped on purpose
    assert facts(rows["a"]) == ("renamed", ["DWH.stg.S.b"], [], "") and facts(rows["b"]) == ("renamed", ["DWH.stg.S.a"], [], "")
    rows = sql_rows("insert into dw.T (a, b, c) select 1, getdate(), x from stg.S")
    assert facts(rows["a"]) == ("constant", [], [], "1") and facts(rows["b"]) == ("generated", [], [], "GETDATE()")
    assert facts(rows["c"]) == ("renamed", ["DWH.stg.S.x"], [], "")
    rows = sql_rows("insert into dw.T (a) select x from stg.R r join stg.S s on r.id = s.id")  # x, not a, is the candidate
    assert facts(rows["a"]) == ("uncertain", [], ["DWH.stg.R.x", "DWH.stg.S.x"], "")
    rows = sql_rows("with c as (select x from stg.S) insert into dw.T (a) select x from c")  # the CTE is not a table
    assert facts(rows["a"]) == ("renamed", ["DWH.stg.S.x"], [], "")
    assert sql_rows("insert into dw.T (a, b) select * from stg.S")["*"]["kind"] == "unresolved"


def test_merge_statements_are_traced_through_their_branches():
    rows = sql_rows("""MERGE dw.Target AS t USING (SELECT k, a, b FROM stg.Src) AS s ON t.k = s.k
                       WHEN MATCHED THEN UPDATE SET t.total = s.a + s.b, t.label = 'x', t.runs = t.runs + 1, t.A = s.a
                       WHEN NOT MATCHED THEN INSERT (k, total, label, a) VALUES (s.k, s.a, 'new', s.a);""")
    assert facts(rows["total"]) == ("derived", ["DWH.stg.Src.a", "DWH.stg.Src.b"], [], "")
    assert facts(rows["k"]) == ("copied", ["DWH.stg.Src.k"], [], "")
    assert facts(rows["label"]) == ("constant", [], [], "'x'; 'new'")
    assert facts(rows["runs"]) == ("derived", ["DWH.dw.Target.runs"], [], "")  # its own value before the statement
    assert facts(rows["A"]) == ("copied", ["DWH.stg.Src.a"], [], "") and "a" not in rows  # one row whatever the spelling


def test_merge_does_not_guess_which_side_an_unqualified_column_is_on():
    rows = sql_rows("""MERGE dw.T AS t USING stg.S AS s ON t.k = s.k
                       WHEN MATCHED THEN UPDATE SET a = x, b = (SELECT MAX(q.z) FROM stg.Q q WHERE q.k = s.k);""")
    assert facts(rows["a"]) == ("uncertain", [], ["DWH.dw.T.x", "DWH.stg.S.x"], "") and "verify manually" in rows["a"]["note"]
    assert facts(rows["b"]) == ("derived", ["DWH.stg.Q.z"], [], "")  # the subquery is traced on its own; its filter is not lineage
    rows = sql_rows("""WITH src AS (SELECT k, 1 AS flag, v FROM stg.S) MERGE dw.T AS t USING src ON t.k = src.k
                       WHEN MATCHED THEN UPDATE SET t.flag = src.flag, t.v = src.v;""")
    assert facts(rows["flag"]) == ("constant", [], [], "1") and facts(rows["v"]) == ("copied", ["DWH.stg.S.v"], [], "")


def test_update_statements_are_traced_like_the_update_branch_of_a_merge():
    rows = sql_rows("""update t set t.a = s.x + d.y, b = b + 1, c = 'done', e = s.w, f = v
                       from dw.T t join stg.S s on t.id = s.id left join (select id, y from stg.D) d on d.id = t.id""")
    assert {r["target_table"] for r in rows.values()} == {"DWH.dw.T"}  # the alias t is resolved to the table
    assert facts(rows["a"]) == ("derived", ["DWH.stg.D.y", "DWH.stg.S.x"], [], "")
    assert facts(rows["c"]) == ("constant", [], [], "'done'") and facts(rows["e"]) == ("renamed", ["DWH.stg.S.w"], [], "")
    # b and v are not qualified: the target and every source are candidates
    assert rows["b"]["kind"] == "uncertain" and "DWH.dw.T.b" in rows["b"]["possible_sources"] and "DWH.stg.S.b" in rows["b"]["possible_sources"]
    assert rows["f"]["kind"] == "uncertain" and rows["f"]["sources"] == []
    rows = sql_rows("update dw.T set a = a + 1, b = upper(code) where id > 0")  # only the target to read from: certain
    assert facts(rows["a"]) == ("derived", ["DWH.dw.T.a"], [], "") and facts(rows["b"]) == ("derived", ["DWH.dw.T.code"], [], "")


def test_select_into_is_traced_like_insert_select():
    rows = sql_rows("select s.a, s.b * 2 as double_b, 'x' as tag into dw.N from stg.S s")
    assert {r["target_table"] for r in rows.values()} == {"DWH.dw.N"}
    assert facts(rows["a"]) == ("copied", ["DWH.stg.S.a"], [], "") and facts(rows["double_b"]) == ("derived", ["DWH.stg.S.b"], [], "")
    assert facts(rows["tag"]) == ("constant", [], [], "'x'")
    assert sql_rows("select * into dw.N from stg.S")["*"]["kind"] == "unresolved"  # the column list is not in the statement
    assert sql_rows("select a into #work from stg.S") == {}  # a temporary table is working storage, not a target


def test_insert_exec_ends_at_the_procedure_result():
    rows = sql_rows("insert into dw.T (a, b) exec dbo.usp_get 1")
    assert facts(rows["a"]) == ("procedure", ["procedure dbo.usp_get.result column 1"], [], "")
    assert rows["b"]["sources"] == ["procedure dbo.usp_get.result column 2"]
    whole = sql_rows("insert dw.T execute dbo.usp_get")["*"]
    assert whole["kind"] == "unresolved" and "procedure dbo.usp_get" in whole["note"]


# ---- small data flows built by hand

def comp(name, kind, outs=(), ins=(), props=None, dynamic=""):
    """outs: [(column, properties)] on the output "Out"; ins: [(lineage id, column name, properties)]."""
    return Component(
        ref=name, name=name, kind=kind, class_id="", props=props or {}, connection="DWH", in_cols=[],
        outputs=[Output("Out", {}, [(c, "", p) for c, p in outs])],
        out_ids={f"{name}.{c}": ("Out", c, c if kind == "source" else "") for c, _p in outs},
        in_lineage=[(f"{name}.in.{n}.{i}", n, lid, {"usageType": "readOnly", "externalColumn": "", **p}) for i, (lid, n, p) in enumerate(ins)],
        dynamic=dynamic)


def source(*columns, dynamic=""):
    return comp("S", "source", outs=[(c, {}) for c in columns], props={"OpenRowset": "[stg].[S]"}, dynamic=dynamic)


def destination(*columns):
    """columns: (lineage id, table column)."""
    return comp("D", "destination", ins=[(lid, lid.split(".")[-1], {"externalColumn": target}) for lid, target in columns], props={"OpenRowset": "[dw].[T]"})


def flow_rows(*components, edges=None):
    edges = edges or [(a.ref, "Out", b.ref) for a, b in itertools.pairwise(components)]  # a straight line by default
    df = DataFlow(components={c.ref: c for c in components}, edges=edges)
    pkg = Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Flow", "dataflow", "", dataflow=df)], [])
    return {r["target_column"]: r for r in collineage.column_lineage([pkg])}


def test_a_replacement_changes_only_what_is_read_after_it():
    """Y is computed from X before X is replaced: the replacement is not part of Y."""
    first = comp("Der1", "derived", outs=[("Y", {"Expression": "#{S.X} * 2"})], ins=[("S.X", "X", {})])
    second = comp("Der2", "derived", ins=[("S.X", "X", {"Expression": "#{S.X} + #{S.Z}"}), ("S.Z", "Z", {})])
    rows = flow_rows(source("X", "Z"), first, second, destination(("Der1.Y", "y"), ("S.X", "x")))
    assert facts(rows["y"]) == ("derived", ["DWH.stg.S.X"], [], "") and rows["y"]["via"] == ["Der1"]
    assert facts(rows["x"]) == ("derived", ["DWH.stg.S.X", "DWH.stg.S.Z"], [], "") and rows["x"]["via"] == ["Der2"]


def test_a_replacement_replaces_and_chains():
    literal = comp("Der1", "derived", ins=[("S.X", "X", {"Expression": '"N/A"', "FriendlyExpression": '"N/A"'}), ("S.W", "W", {"Expression": "#{S.V}"}), ("S.V", "V", {})])
    chained = comp("Der2", "derived", ins=[("S.U", "U", {"Expression": "#{S.W}"}), ("S.W", "W", {})])
    rows = flow_rows(source("X", "W", "V", "U"), literal, chained, destination(("S.X", "x"), ("S.U", "u")))
    assert facts(rows["x"]) == ("constant", [], [], '"N/A"')  # the source column is gone, not merely joined by a literal
    assert facts(rows["u"]) == ("derived", ["DWH.stg.S.V"], [], "") and rows["u"]["via"] == ["Der2", "Der1"]


def test_a_replacement_on_another_branch_does_not_apply():
    other = comp("Der", "derived", ins=[("S.A", "A", {"Expression": "#{S.B}"}), ("S.B", "B", {})])
    rows = flow_rows(source("A", "B"), other, destination(("S.A", "a")), edges=[("S", "Out", "Der"), ("S", "Out", "D")])
    assert facts(rows["a"]) == ("copied", ["DWH.stg.S.A"], [], "")


def test_expressions_without_column_ids_are_values_or_candidates_never_sources():
    def derive(expression):
        made = comp("Der", "derived", outs=[("N", {"Expression": expression, "FriendlyExpression": expression})], ins=[("S.Qty", "Qty", {}), ("S.LEN", "LEN", {})])
        return flow_rows(source("Qty", "LEN"), made, destination(("Der.N", "n")))["n"]
    assert facts(derive('"Qty"')) == ("constant", [], [], '"Qty"')  # a string that happens to spell a column name
    assert facts(derive("(DT_WSTR,10)42")) == ("constant", [], [], "(DT_WSTR,10)42")
    assert facts(derive("@[User::Qty]")) == ("generated", [], [], "@[User::Qty]")
    assert facts(derive('LEN("abc") + YEAR(GETDATE())')) == ("generated", [], [], 'LEN("abc") + YEAR(GETDATE())')
    named = derive("Qty * 2")  # a name without an id: at most a candidate
    assert facts(named) == ("uncertain", [], ["DWH.stg.S.Qty"], "") and "verify manually" in named["note"]
    assert derive("Missing * 2")["kind"] == "unresolved"


def test_a_script_component_that_may_write_a_column_makes_it_uncertain():
    script = comp("Scr", "script_component", ins=[("S.a", "a", {"usageType": "readWrite"}), ("S.b", "b", {})])
    rows = flow_rows(source("a", "b"), script, destination(("S.a", "a"), ("S.b", "b")))
    assert facts(rows["a"]) == ("uncertain", [], ["DWH.stg.S.a", "DWH.stg.S.b"], "") and "verify manually" in rows["a"]["note"]
    assert facts(rows["b"]) == ("copied", ["DWH.stg.S.b"], [], "")  # read only: it passes through unchanged


def test_a_lookup_can_replace_an_input_column_with_a_reference_column():
    lookup = comp("Lkp", "lookup", ins=[("S.name", "name", {"CopyFromReferenceColumn": "clean_name"})], props={"OpenRowset": "[ref].[Names]"})
    rows = flow_rows(source("name"), lookup, destination(("S.name", "name")))
    assert facts(rows["name"]) == ("derived", ["DWH.ref.Names.clean_name"], [], "")


def test_a_table_known_only_at_run_time_is_a_candidate():
    rows = flow_rows(source("a", dynamic="table comes from variable User::Tbl at run time; its design-time value was used"), destination(("S.a", "a")))
    assert facts(rows["a"]) == ("uncertain", [], ["DWH.stg.S.a"], "") and "run time" in rows["a"]["note"]


def test_destination_rows_follow_the_mapping_not_the_column_names():
    lookup = comp("Lkp", "lookup", outs=[("Name", {"CopyFromReferenceColumn": "Name"})], props={"OpenRowset": "[ref].[R]"})
    dest = comp("D", "destination", props={"OpenRowset": "[dw].[T]"}, ins=[
        ("S.Name", "Name", {"externalColumn": "SrcName"}), ("Lkp.Name", "Name", {"externalColumn": "RefName"}), ("S.Unused", "Unused", {})])
    rows = flow_rows(source("Name", "Unused"), lookup, dest)
    assert sorted(rows) == ["RefName", "SrcName"]  # a column mapped to no table column is not written
    assert rows["SrcName"]["sources"] == ["DWH.stg.S.Name"] and rows["RefName"]["sources"] == ["DWH.ref.R.Name"]
    assert rows["SrcName"]["component"] == "D"


def test_columns_with_the_same_name_on_two_outputs_are_kept_apart():
    aggregate = Component(
        ref="Agg", name="Agg", kind="aggregate", class_id="", props={}, connection=None, in_cols=[],
        outputs=[Output("O1", {}, [("Total", "", {"AggregationColumnId": "#{S.a}"})]), Output("O2", {}, [("Total", "", {"AggregationColumnId": "#{S.b}"})]),
                 Output("O3", {}, [("Rows", "", {"AggregationColumnId": "0"})])],
        out_ids={"Agg.O1.Total": ("O1", "Total", ""), "Agg.O2.Total": ("O2", "Total", ""), "Agg.O3.Rows": ("O3", "Rows", "")},
        in_lineage=[("Agg.in.a", "a", "S.a", {}), ("Agg.in.b", "b", "S.b", {})])
    rows = flow_rows(source("a", "b"), aggregate, destination(("Agg.O1.Total", "total_a"), ("Agg.O2.Total", "total_b"), ("Agg.O3.Rows", "row_count")))
    assert rows["total_a"]["sources"] == ["DWH.stg.S.a"] and rows["total_b"]["sources"] == ["DWH.stg.S.b"]
    assert facts(rows["row_count"]) == ("generated", [], [], "count of rows in 'Agg'")


def test_a_column_that_refers_to_itself_is_unresolved_not_a_constant():
    loop = comp("Der", "derived", outs=[("N", {"Expression": "#{Der.N} + 1"})])
    row = flow_rows(source("a"), loop, destination(("Der.N", "n")))["n"]
    assert row["kind"] == "unresolved" and "refers back to itself" in row["note"]


def test_a_candidate_that_is_also_certain_is_reported_once_as_certain():
    script = comp("Scr", "script_component", outs=[("Out1", {})], ins=[("S.a", "a", {})])
    both = comp("Der", "derived", outs=[("N", {"Expression": "#{S.a} + #{Scr.Out1}"})], ins=[("S.a", "a", {}), ("Scr.Out1", "Out1", {})])
    row = flow_rows(source("a"), script, both, destination(("Der.N", "n")))["n"]
    assert facts(row) == ("derived", ["DWH.stg.S.a"], [], "")


def command(sql, *columns):
    """An OLE DB command; columns are (lineage id, parameter number)."""
    return comp("Cmd", "oledb_command", props={"SqlCommand": sql}, ins=[(lid, lid.split(".")[-1], {"externalColumn": f"Param_{n}"}) for lid, n in columns])


def test_an_ole_db_command_writes_the_columns_its_parameters_are_mapped_to():
    update = command("UPDATE [dw].[Dim] SET [Descr] = ?, [Tag] = 'x?', [Runs] = [Runs] + 1, [Total] = ? * 2 WHERE [Id] = ?", ("S.d", 0), ("S.q", 1), ("S.id", 2))
    rows = flow_rows(source("d", "q", "id"), update)
    assert {r["target_table"] for r in rows.values()} == {"DWH.dw.Dim"} and {r["component"] for r in rows.values()} == {"Cmd"}
    assert facts(rows["Descr"]) == ("renamed", ["DWH.stg.S.d"], [], "")
    assert facts(rows["Tag"]) == ("constant", [], [], "'x?'")  # a question mark inside a string is not a parameter
    assert facts(rows["Runs"]) == ("derived", ["DWH.dw.Dim.Runs"], [], "") and facts(rows["Total"]) == ("derived", ["DWH.stg.S.q"], [], "")
    assert "Id" not in rows  # the key only selects the row
    insert = command("INSERT INTO dw.Log (a, b) VALUES (?, ?)", ("S.d", 0))
    rows = flow_rows(source("d"), insert)
    assert facts(rows["a"]) == ("renamed", ["DWH.stg.S.d"], [], "") and rows["b"]["kind"] == "unresolved" and "parameter 1" in rows["b"]["note"]
    procedure = command("EXEC dbo.usp_save ?, ?", ("S.d", 0))
    assert flow_rows(source("d"), procedure)["*"]["kind"] == "unresolved"  # a procedure call: counted, not traced


def test_a_sql_server_destination_is_a_destination():
    from modernizer.dtsx import component_kind
    assert component_kind("Microsoft.SQLServerDestination") == "destination"
    bulk = comp("D", "destination", props={"BulkInsertTableName": "[dw].[Bulk]"}, ins=[("S.a", "a", {"externalColumn": "a"})])
    assert flow_rows(source("a"), bulk)["a"]["target_table"] == "DWH.dw.Bulk"


def test_a_script_component_that_ends_the_flow_is_counted():
    sink = comp("Writer", "script_component", ins=[("S.a", "a", {})])
    row = flow_rows(source("a"), sink)["*"]
    assert row["kind"] == "unresolved" and row["component"] == "Writer" and "ends the data flow" in row["note"]


def test_the_same_packages_always_give_the_same_file(tmp_path):
    """Deterministic: two runs over the same input write identical bytes."""
    for name in ("a.csv", "b.csv"):
        collineage.write_csv(collineage.column_lineage(parse_folder(REAL)), tmp_path / name)
    assert (tmp_path / "a.csv").read_bytes() == (tmp_path / "b.csv").read_bytes()


def test_assess_writes_the_file_and_the_impact_command_reads_packages(tmp_path, capsys):
    main(["assess", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "--out", str(tmp_path), "--target", "duckdb"])
    out = capsys.readouterr().out
    assert "column lineage:" in out and (tmp_path / "column_lineage.csv").read_text(encoding="utf-8").startswith("package,task,component,target_table,target_column,kind,sources,possible_sources,value,via,note")
    main(["column-impact", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "AdventureWorksLTDW2012.SalesLT.Address.City"])
    assert "1 target column(s) depend on" in capsys.readouterr().out
    main(["column-impact", str(REAL / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"), "No.Such.Table.Column"])
    assert "is not read by any traced column" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["column-impact", str(tmp_path / "no_such_folder"), "a.b.c.d"])

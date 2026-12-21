"""Regression tests for defects found by an independent review. Each test names the input that used to go wrong."""
import re
from decimal import Decimal

import pytest

from modernizer import procs, reconcile, sqlx
from modernizer.assess import assess, is_reject_path
from modernizer.cli import main
from modernizer.dbtgen import Generator
from modernizer.dtsx import Component, DataFlow, Output, parse_folder

DTS = 'xmlns:DTS="www.microsoft.com/SqlServer/Dts"'


def package(name, components, paths=""):
    """A minimal package with one data flow."""
    return f"""<DTS:Executable {DTS} DTS:refId="Package" DTS:ExecutableType="Microsoft.Package" DTS:ObjectName="{name}">
  <DTS:ConnectionManagers><DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[DWH]" DTS:CreationName="OLEDB" DTS:DTSID="{{1}}" DTS:ObjectName="DWH">
    <DTS:ObjectData><DTS:ConnectionManager DTS:ConnectionString="Data Source=.;Initial Catalog=DWH;" /></DTS:ObjectData></DTS:ConnectionManager></DTS:ConnectionManagers>
  <DTS:Executables><DTS:Executable DTS:refId="Package\\DF" DTS:ExecutableType="Microsoft.Pipeline" DTS:ObjectName="DF"><DTS:ObjectData><pipeline>
    <components>{components}</components><paths>{paths}</paths></pipeline></DTS:ObjectData></DTS:Executable></DTS:Executables></DTS:Executable>"""


def component(name, cls, props="", extra=""):
    conn = '<connections><connection connectionManagerRefId="Package.ConnectionManagers[DWH]" /></connections>'
    return (f'<component refId="Package\\DF\\{name}" componentClassID="{cls}" name="{name}"><properties>{props}</properties>{conn}{extra}</component>')


def prop(name, value):
    return f'<property name="{name}">{value}</property>'


def generate(tmp_path, *packages, target="duckdb"):
    for i, xml in enumerate(packages):
        (tmp_path / f"p{i}.dtsx").write_text(xml, encoding="utf-8")
    pk = parse_folder(tmp_path)
    r = assess(pk)
    g = Generator(pk, r, target).run()
    g.write(tmp_path / "out")
    return pk, r, g


def test_a_destination_without_input_still_gets_a_model_so_readers_resolve(tmp_path):
    writer = package("Writer", component("Dest", "Microsoft.OLEDBDestination", prop("OpenRowset", "[dw].[Orphan]")))
    reader = package("Reader",
                     component("Src", "Microsoft.OLEDBSource", prop("OpenRowset", "[dw].[Orphan]"),
                               '<outputs><output name="Out"><outputColumns><outputColumn name="Id" dataType="i4" /></outputColumns></output></outputs>')
                     + component("Dest", "Microsoft.OLEDBDestination", prop("OpenRowset", "[dw].[Copy]")),
                     '<path startId="Package\\DF\\Src.Outputs[Out]" endId="Package\\DF\\Dest.Inputs[In]" />')
    _pk, r, g = generate(tmp_path, writer, reader)
    names = {m.name for m in g.models}
    assert names == {"int_orphan", "int_copy"} and len(g.models) == r["totals"]["models"]
    orphan = next(m for m in g.models if m.name == "int_orphan")
    assert orphan.rank == 2 and any("no input" in n for n in orphan.notes)
    assert "{{ ref('int_orphan') }}" in (tmp_path / "out/models/intermediate/int_copy.sql").read_text(encoding="utf-8")


def test_non_ascii_names_are_written_as_utf8(tmp_path):
    src = component("Src", "Microsoft.OLEDBSource", prop("OpenRowset", "[dbo].[Клиент]"),
                    '<outputs><output name="Out"><outputColumns><outputColumn name="Größe" dataType="i4" /></outputColumns></output></outputs>')
    dest = component("Dest", "Microsoft.OLEDBDestination", prop("OpenRowset", "[dw].[Kunde]"))
    generate(tmp_path, package("P", src + dest, '<path startId="Package\\DF\\Src.Outputs[Out]" endId="Package\\DF\\Dest.Inputs[In]" />'))
    text = (tmp_path / "out/models/intermediate/int_kunde.sql").read_bytes().decode("utf-8")
    assert '"Größe"' in text
    assert "Клиент" in (tmp_path / "out/models/staging/_sources.yml").read_bytes().decode("utf-8")


def test_reserved_words_and_odd_component_names_give_valid_sql(tmp_path):
    src = component("Order", "Microsoft.OLEDBSource", prop("OpenRowset", "[dbo].[T]"),
                    '<outputs><output name="Out"><outputColumns><outputColumn name="Group" dataType="i4" />'
                    '<outputColumn name="Line Total" dataType="r8" /></outputColumns></output></outputs>')
    dest = component("1st Dest", "Microsoft.OLEDBDestination", prop("OpenRowset", "[dw].[T2]"))
    _pk, _r, g = generate(tmp_path, package("P", src + dest, '<path startId="Package\\DF\\Order.Outputs[Out]" endId="Package\\DF\\1st Dest.Inputs[In]" />'))
    name, body = g.models[0].ctes[0]
    assert name == "step_order" and 'select "Group", "Line Total"' in body


def test_pivot_and_tablesample_survive_table_replacement():
    sql, _notes, _ = sqlx.to_dbt_sql("select Id, a, b from dbo.T pivot (sum(x) for y in ([a],[b])) p", lambda t: "{{ ref('t') }}", "tsql")
    assert "PIVOT" in sql.upper() and "{{ ref('t') }}" in sql


@pytest.mark.parametrize("sql,expected", [
    ("SET NOCOUNT ON; EXEC dbo.LoadIt ?", "proc"),
    ("declare @d date = ?; select * from dbo.T where d > @d", "unparsed"),
    ("select a from dbo.T", "query"),
])
def test_source_kind_looks_at_the_whole_batch(sql, expected):
    assert sqlx.source_kind(sql) == expected


def test_temp_tables_are_not_sources():
    assert sqlx.source_tables("select * from #staging s join dbo.Real r on r.id = s.id") == ["dbo.Real"]
    _sql, notes, _ = sqlx.to_dbt_sql("select * from #staging", lambda t: "{{ ref('x') }}", "duckdb")
    assert any("temporary table" in n for n in notes)


def flow_with_file_destination(dest_name, output_name="Out", connection=None):
    df = DataFlow()
    df.components["src"] = Component("src", "Src", "source", "", {}, None, [], [Output(output_name, {}, [])])
    df.components["dst"] = Component("dst", dest_name, "file_destination", "", {}, connection, [], [])
    df.edges.append(("src", output_name, "dst"))
    return df, df.components["dst"]


@pytest.mark.parametrize("name,output,reject", [
    ("Write badges", "Out", False), ("Export Failed Payments", "Out", False), ("ErrorLog extract", "Out", False),
    ("Reject file", "Out", True), ("Dump", "Rejects", True), ("Dump", "Lookup No Match Output", True),
    ("Invalid rows", "Out", True), ("FF_BadgeExport", "Out", False), ("Error rows", "Out", True),
])
def test_reject_files_are_recognised_by_whole_words(name, output, reject):
    assert is_reject_path(*flow_with_file_destination(name, output)) is reject


def test_diff_refuses_results_it_cannot_read(tmp_path, capsys):
    (tmp_path / "empty.csv").write_text("", encoding="utf-8")
    (tmp_path / "ok.csv").write_text("row_count,3\nAmount.sum,10.00\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["reconcile-diff", str(tmp_path / "empty.csv"), str(tmp_path / "empty.csv")])
    assert e.value.code == 2 and "no row_count" in capsys.readouterr().err
    (tmp_path / "semi.csv").write_text("check_name;check_value\nrow_count;3\nAmount.sum;10\n", encoding="utf-8")
    (tmp_path / "utf16.csv").write_text("row_count\t3\nAmount.sum\t10.0\n", encoding="utf-16")
    main(["reconcile-diff", str(tmp_path / "semi.csv"), str(tmp_path / "utf16.csv")])
    assert "0 difference(s)" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        main(["reconcile-diff", str(tmp_path / "ok.csv"), str(tmp_path / "ok.csv"), "--tolerance", "abc"])
    assert e.value.code == 2 and "must be a number" in capsys.readouterr().err


def test_tolerance_applies_to_sums_only():
    old, new = {"row_count": "10", "a.sum": "5.00", "a.non_null": "10"}, {"row_count": "9", "a.sum": "5.01", "a.non_null": "9"}
    assert [d[0] for d in reconcile.diff(old, new, Decimal("1"))] == ["a.non_null", "row_count"]
    assert reconcile.diff({"a.sum": "NaN"}, {"a.sum": "NaN"}) == []


def test_new_side_query_quotes_reserved_column_names():
    sql = reconcile.new_query("m", [("From", "numeric"), ("Case", "text")], "duckdb")
    assert '"From"' in sql and '"Case"' in sql


def test_procedure_inventory_edge_cases(tmp_path):
    (tmp_path / "a.sql").write_text("""ALTER PROCEDURE dbo.One AS TRUNCATE TABLE dbo.T; SELECT 1 AS x INTO dbo.Z FROM dbo.A;
GO
CREATE PROCEDURE db1.dbo.Three AS SELECT 'it''s -- not a comment' AS s FROM dbo.A; UPDATE dbo.B SET x = 1;""", encoding="utf-8")
    (tmp_path / "b.sql").write_text("CREATE PROC dbo.Wide AS DELETE FROM dbo.C;", encoding="utf-16")
    found = procs.load(tmp_path)
    assert set(found) == {"dbo.one", "dbo.three", "dbo.wide"}
    one = found["dbo.one"]
    assert one.counts["truncate"] == 1 and one.counts["select_into"] == 1 and one.changes_data
    assert found["dbo.three"].counts["update"] == 1 and found["dbo.wide"].counts["delete"] == 1


def test_doctype_after_a_long_comment_is_still_refused(tmp_path):
    (tmp_path / "x.dtsx").write_text("<!--" + "a" * 6000 + '--><!DOCTYPE x [<!ENTITY a "b">]><DTS:Executable ' + DTS + "/>", encoding="utf-8")
    pk = parse_folder(tmp_path)
    assert pk[0].tasks[0].kind == "unreadable_package" and "document type" in pk[0].tasks[0].note


def test_a_single_package_file_can_be_assessed(tmp_path):
    f = tmp_path / "one.dtsx"
    f.write_text(package("One", component("Dest", "Microsoft.OLEDBDestination", prop("OpenRowset", "[dw].[T]"))), encoding="utf-8")
    assert [p.name for p in parse_folder(f)] == ["One"]


def test_cycle_wave_holds_only_the_packages_in_the_cycle(tmp_path):
    def copy(name, source, target):
        src = component("Src", "Microsoft.OLEDBSource", prop("OpenRowset", source))
        dst = component("Dst", "Microsoft.OLEDBDestination", prop("OpenRowset", target))
        return package(name, src + dst, '<path startId="Package\\DF\\Src.Outputs[Out]" endId="Package\\DF\\Dst.Inputs[In]" />')
    for i, xml in enumerate([copy("A", "[dw].[B]", "[dw].[A]"), copy("B", "[dw].[A]", "[dw].[B]"), copy("C", "[dw].[A]", "[dw].[C]"), copy("D", "[src].[X]", "[dw].[D]")]):
        (tmp_path / f"{i}.dtsx").write_text(xml, encoding="utf-8")
    r = assess(parse_folder(tmp_path))
    assert r["waves"] == [["D"], ["A", "B"], ["C"]] and r["cycles"] == [["A", "B"]]


def sql_package(sql):
    from modernizer.dtsx import Connection, Package, Task
    return Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Load", "sql", "", sql=sql, connection="DWH")], [])


def test_select_into_becomes_a_model_like_insert_select(tmp_path):
    packages = [sql_package("select s.a, s.b * 2 as double_b into dw.FactNew from stg.S s")]
    result = assess(packages)
    assert [(i["kind"], i["mode"]) for i in result["items"]] == [("sql_select_into", "review")]
    assert [(e["src"], e["dst"]) for e in result["edges"]] == [("DWH.stg.S", "DWH.dw.FactNew")]
    Generator(packages, result, "duckdb").run().write(tmp_path)
    model = (tmp_path / "models" / "marts" / "fct_new.sql").read_text(encoding="utf-8")
    assert "full-rebuild table" in model and "double_b" in model and " into " not in model.lower().split("todo")[-1].split("\n", 1)[1]


def test_insert_exec_is_scored_as_manual_work_and_an_aliased_update_names_the_real_table():
    result = assess([sql_package("insert into dw.FactOld (a) exec dbo.usp_load 1")])
    assert [(i["kind"], i["mode"]) for i in result["items"]] == [("sql_insert_exec", "manual")] and result["writers"] == []
    result = assess([sql_package("update t set t.a = s.x from dw.T t join stg.S s on t.id = s.id")])
    assert [(e["src"], e["dst"]) for e in result["edges"]] == [("DWH.stg.S", "DWH.dw.T")]  # not DWH.dbo.t


def test_a_select_into_a_temporary_table_is_not_a_model():
    result = assess([sql_package("select a into #work from stg.S")])
    assert [(i["kind"], i["mode"]) for i in result["items"]] == [("sql_temp", "manual")] and result["writers"] == []  # it fills working storage, it is no query for a variable


def test_a_table_id_is_split_from_the_right_and_a_written_catalog_wins():
    assert sqlx.TableId.parse("A.B.dw.FactOrders") == ("A.B", "dw", "FactOrders")  # a catalog may contain dots
    assert str(sqlx.TableId("DWH", "dw", "T")) == "DWH.dw.T" and sqlx.TableId.parse("DWH.dw.T").in_catalog == "dw.T"
    assert sqlx.table_id("DWH", "dw.T") == "DWH.dw.T" and sqlx.table_id("DWH", "Sales.dbo.Orders") == "Sales.dbo.Orders"
    assert sqlx.written_name("[Other].[dbo].[T]") == "Other.dbo.T" and sqlx.written_name("[dw].[T]") == "dw.T" and sqlx.written_name("T") == "dbo.T"


def test_tables_in_other_databases_keep_their_database(tmp_path):
    """One query reads two other databases, on a connection whose own database name contains a dot."""
    from modernizer.dtsx import Connection, Package, Task
    from modernizer.report import mermaid
    sql = "insert into dw.FactOrders (a, b) select o.a, c.b from Sales.dbo.Orders o join CRM.dbo.Cust c on o.id = c.id join stg.Local l on l.id = o.id"
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=A.B;")}, [Task("t", "Load", "sql", "", sql=sql, connection="DWH")], [])]
    result = assess(packages)
    assert sorted(e["src"] for e in result["edges"]) == ["A.B.stg.Local", "CRM.dbo.Cust", "Sales.dbo.Orders"]
    assert [(w.table, w.model) for w in result["writers"]] == [("A.B.dw.FactOrders", "fct_orders")]
    chart = mermaid(result["edges"])
    assert "subgraph A_B[A.B]" in chart and 'A_B_dw_FactOrders["dw.FactOrders"]' in chart and "subgraph Sales[Sales]" in chart
    Generator(packages, result, "duckdb").run().write(tmp_path)
    sources = (tmp_path / "models" / "staging" / "_sources.yml").read_text(encoding="utf-8")
    for database, schema in (("A.B", "stg"), ("CRM", "dbo"), ("Sales", "dbo")):
        assert re.search(rf"database: {re.escape(database)}\s+schema: {schema}", sources), (database, schema)
    model = (tmp_path / "models" / "marts" / "fct_orders.sql").read_text(encoding="utf-8")
    assert "ref('stg_sales_dbo__orders')" in model and "ref('stg_crm_dbo__cust')" in model and "ref('stg_a_b_stg__local')" in model
    assert "[A.B].[dw].[FactOrders]" in reconcile.old_query("A.B.dw.FactOrders", [("a", "int")])


def test_a_destination_in_another_database_keeps_it():
    from modernizer.assess import dest_table
    from modernizer.dtsx import Connection, Package
    pkg = Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [], [])
    there = Component("D", "D", "destination", "", {"OpenRowset": "[Archive].[dbo].[Orders]"}, "DWH", [], [])
    here = Component("D", "D", "destination", "", {"OpenRowset": "[dw].[Orders]"}, "DWH", [], [])
    assert dest_table(pkg, there) == "Archive.dbo.Orders" and dest_table(pkg, here) == "DWH.dw.Orders"

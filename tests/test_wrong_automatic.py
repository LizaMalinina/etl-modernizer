"""Cases where a model was marked AUTO and did not do what the package does (issue 25).

Each test builds the smallest data flow that shows the case, and where rows decide it, runs the
generated SQL in DuckDB.
"""
import pytest
from test_outputs import flow_component, rows_of

from modernizer import collineage
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import (
    Aggregation,
    Component,
    Connection,
    DataFlow,
    Output,
    Package,
    Task,
    parse_folder,
)

SOURCE = {"outs": [("k", {}), ("v", {})]}


def model_of(gen, table):
    return next(m for m in gen.models if m.table.lower().endswith(table.lower()))


def destination(name, table, columns=("k", "v")):
    return flow_component(name, "destination", {"OpenRowset": f"[dw].[{table}]"}, ins=list(columns), col_map=[(c, c, "i4") for c in columns])


def estate(*components, edges, edge_inputs=None, target="duckdb"):
    flow = DataFlow(components={c.ref: c for c in components}, edges=edges, edge_inputs=edge_inputs or {})
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Flow", "dataflow", "", dataflow=flow)], [])]
    result = assess(packages)
    return packages, result, Generator(packages, result, target).run()


def sql_of(model):
    return "\n".join(body for _name, body in model.ctes)


# ---- error outputs
def test_rows_from_a_sources_error_output_are_a_placeholder_and_manual_work():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    source.error_outputs = ["Errors"]
    _p, _r, gen = estate(source, destination("Good", "Good"), destination("Bad", "BadRows"), edges=[("Src", "Out", "Good"), ("Src", "Errors", "Bad")])
    bad, good = model_of(gen, "BadRows"), model_of(gen, "Good")
    assert bad.rank == 2 and any("failed on at run time" in note for note in bad.notes) and "where 1 = 0" in sql_of(bad)
    assert good.rank == 0 and "where 1 = 0" not in sql_of(good)
    assert rows_of(gen, bad, {"stg_dwh_stg__s": ("k int, v int", [(1, 1)])}) == []  # it claims no rows, where it used to claim every row


def lookup_with_error_output():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    lookup = Component("Lk", "Lk", "lookup", "", {"OpenRowset": "[ref].[Country]"}, "DWH", [("k", {"JoinToReferenceColumn": "code"}), ("v", {})],
                       [Output("Lookup Match Output", {}, [("name", "wstr", {"CopyFromReferenceColumn": "name"})], disposition="RedirectRow")],
                       error_outputs=["Lookup Error Output"])
    return estate(source, lookup, destination("Matched", "Matched", ("k", "v", "name")), destination("Unmatched", "Unmatched"),
                  edges=[("Src", "Out", "Lk"), ("Lk", "Lookup Match Output", "Matched"), ("Lk", "Lookup Error Output", "Unmatched")])


def test_a_lookups_error_output_holds_the_rows_without_a_match_not_the_matched_ones():
    _p, _r, gen = lookup_with_error_output()
    tables = {"stg_dwh_stg__s": ("k int, v int", [(1, 10), (2, 20)]), "stg_dwh_ref__country": ("code int, name varchar", [(1, "EE")])}
    unmatched, matched = model_of(gen, "Unmatched"), model_of(gen, "Matched")
    assert rows_of(gen, unmatched, tables) == [(2, 20)] and rows_of(gen, matched, tables) == [(1, 10, "EE")]
    assert unmatched.rank == 1 and any("its error output is generated as the rows without a match" in note for note in unmatched.notes)


# ---- sort
def sort_component(**props):
    return Component("Sort", "Sort", "sort", "", props, None, [("k", {"NewSortKeyPosition": "1"}), ("v", {"NewSortKeyPosition": "0"})],
                     [Output("Out", {}, [("k", "i4", {}), ("v", "i4", {})])])


def test_a_sort_that_removes_duplicates_keeps_one_row_per_key_and_is_not_automatic():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    sort = sort_component(EliminateDuplicates="true")
    assert sort.removes_duplicates and sort.sort_keys == ["k"]
    _p, result, gen = estate(source, sort, destination("Dst", "T"), edges=[("Src", "Out", "Sort"), ("Sort", "Out", "Dst")])
    model = model_of(gen, "T")
    rows = rows_of(gen, model, {"stg_dwh_stg__s": ("k int, v int", [(1, 10), (1, 11), (2, 20)])})
    assert [k for k, _v in rows] == [1, 2] and len(rows[0]) == 2  # one row per key, and no helper column
    assert model.rank == 1 and any("one row per (k) is kept" in note for note in model.notes)
    assert [(i["kind"], i["mode"]) for i in result["items"] if i["item"] == "Sort"] == [("sort_distinct", "review")]


def test_a_plain_sort_is_still_dropped_and_one_without_keys_is_manual_work():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    _p, result, gen = estate(source, sort_component(EliminateDuplicates="false"), destination("Dst", "T"), edges=[("Src", "Out", "Sort"), ("Sort", "Out", "Dst")])
    assert model_of(gen, "T").rank == 0 and "row_number" not in sql_of(model_of(gen, "T"))
    assert [i["kind"] for i in result["items"] if i["item"] == "Sort"] == ["sort"]
    keyless = Component("Sort", "Sort", "sort", "", {"EliminateDuplicates": "true"}, None, [("k", {}), ("v", {})], [Output("Out", {}, [])])
    _p, _r, gen = estate(source, keyless, destination("Dst", "T"), edges=[("Src", "Out", "Sort"), ("Sort", "Out", "Dst")])
    assert model_of(gen, "T").rank == 2 and any("sort keys are not known" in note for note in model_of(gen, "T").notes)


# ---- aggregate
def test_each_output_of_an_aggregate_gets_its_own_grouping():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, outs=[("k", {}), ("g", {}), ("amt", {})])
    aggregate = Component("Agg", "Agg", "aggregate", "", {}, None, [("k", {}), ("g", {}), ("amt", {})],
                          [Output("ByK", {}, [("k", "i4", {}), ("total", "i4", {})]), Output("ByG", {}, [("g", "i4", {}), ("n", "i4", {})])],
                          aggregations=[Aggregation("ByK", "k", "group by", "k"), Aggregation("ByK", "total", "sum", "amt"),
                                        Aggregation("ByG", "g", "group by", "g"), Aggregation("ByG", "n", "count", "k")])
    _p, _r, gen = estate(source, aggregate, destination("D1", "ByK", ("k", "total")), destination("D2", "ByG", ("g", "n")),
                         edges=[("Src", "Out", "Agg"), ("Agg", "ByK", "D1"), ("Agg", "ByG", "D2")])
    tables = {"stg_dwh_stg__s": ("k int, g int, amt int", [(1, 7, 10), (1, 8, 5), (2, 7, 1)])}
    assert rows_of(gen, model_of(gen, "ByK"), tables) == [(1, 15), (2, 1)]
    assert rows_of(gen, model_of(gen, "ByG"), tables) == [(7, 2), (8, 1)]


def test_an_aggregate_column_without_a_stated_input_is_not_guessed_from_its_name():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    aggregate = Component("Agg", "Agg", "aggregate", "", {}, None, [("k", {}), ("v", {})], [Output("Out", {}, [("k", "i4", {}), ("v", "i4", {})])],
                          aggregations=[Aggregation("Out", "k", "group by", "k"), Aggregation("Out", "v", "sum", "")])
    _p, _r, gen = estate(source, aggregate, destination("Dst", "T"), edges=[("Src", "Out", "Agg"), ("Agg", "Out", "Dst")])
    model = model_of(gen, "T")
    assert "sum(v)" not in sql_of(model) and "null /* TODO sum of which column? */ as v" in sql_of(model)
    assert model.rank == 2 and any("does not say which input column v (sum) is computed from" in note for note in model.notes)


# ---- data conversion
@pytest.mark.parametrize("code,sql_type,rank", [("guid", "UUID", 0), ("ui8", "DECIMAL(20, 0)", 0), ("dbTimeStamp2", "TIMESTAMP", 0),
                                                ("dbTime", "TEXT", 2), ("dbTimeStampOffset", "TEXT", 2), ("not_a_type", "TEXT", 2)])
def test_a_conversion_to_a_type_without_a_target_type_is_manual_work(code, sql_type, rank):
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    convert = Component("Conv", "Conv", "convert", "", {}, None, [("k", {}), ("v", {})],
                        [Output("Out", {}, [("v2", code, {"SourceInputColumnLineageID": "#{P.Columns[v]}"})])])
    _p, _r, gen = estate(source, convert, destination("Dst", "T", ("k", "v2")), edges=[("Src", "Out", "Conv"), ("Conv", "Out", "Dst")])
    model = model_of(gen, "T")
    assert f"cast(v as {sql_type}) as v2" in sql_of(model) and model.rank == rank
    assert any("has no target type for" in note for note in model.notes) == (rank == 2)


def test_every_type_code_the_tool_knows_is_known_to_all_three_type_tables():
    from modernizer import dbtgen, reconcile, standin
    converted = set(dbtgen.DTYPES)
    assert converted <= set(standin.DUCKDB_TYPES), converted - set(standin.DUCKDB_TYPES)
    classed = reconcile.NUMERIC | reconcile.DATE | {"bool", "guid", "bytes", "image"}  # the last four are compared as "other"
    assert converted <= classed, converted - classed


# ---- conditional split
def split_estate(target="duckdb", listed_in_reverse=False):
    """Three outputs: Big (k > 10) is tested before Positive (k > 0); the rest goes to the default output."""
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    outputs = [Output("Big", {"FriendlyExpression": "k > 10", "EvaluationOrder": "0"}, []), Output("Positive", {"FriendlyExpression": "k > 0", "EvaluationOrder": "1"}, []),
               Output("Rest", {}, [])]
    split = Component("Split", "Split", "split", "", {}, None, [("k", {}), ("v", {})], outputs[::-1] if listed_in_reverse else outputs)
    return split, estate(source, split, destination("D1", "Big"), destination("D2", "Positive"), destination("D3", "Rest"),
                         edges=[("Src", "Out", "Split"), ("Split", "Big", "D1"), ("Split", "Positive", "D2"), ("Split", "Rest", "D3")], target=target)


@pytest.mark.parametrize("listed_in_reverse", [False, True])
def test_a_row_leaves_a_split_through_the_first_output_whose_condition_it_meets(listed_in_reverse):
    split, (_p, _r, gen) = split_estate(listed_in_reverse=listed_in_reverse)
    assert split.conditions == [("Big", "k > 10"), ("Positive", "k > 0")]  # the order SSIS tests them in, however the package lists them
    tables = {"stg_dwh_stg__s": ("k int, v int", [(20, 1), (5, 2), (-1, 3), (None, 4)])}
    assert rows_of(gen, model_of(gen, "Big"), tables) == [(20, 1)]
    assert rows_of(gen, model_of(gen, "Positive"), tables) == [(5, 2)]  # 20 is positive too, and is not here
    assert rows_of(gen, model_of(gen, "Rest"), tables) == [(-1, 3), (None, 4)]  # a NULL condition is not met


def test_the_split_is_written_the_same_way_for_every_target():
    for target in ("duckdb", "fabric", "tsql", "snowflake"):
        _split, (_p, _r, gen) = split_estate(target=target)
        assert "end = 0" in sql_of(model_of(gen, "Rest")) and "coalesce" not in sql_of(model_of(gen, "Rest")).lower()
        assert "and case when (" in sql_of(model_of(gen, "Positive"))


# ---- slowly changing dimension
def test_a_composite_business_key_is_the_whole_key_of_the_snapshot():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, outs=[("Company", {}), ("CustNo", {}), ("Name", {})])
    scd = Component("SCD", "SCD", "scd", "", {}, None, [("Company", {"ColumnType": "1"}), ("CustNo", {"ColumnType": "1"}), ("Name", {"ColumnType": "3"})], [Output("Out", {}, [])])
    _p, _r, gen = estate(source, scd, destination("Dst", "DimCustomer", ("Company", "CustNo", "Name")), edges=[("Src", "Out", "SCD"), ("SCD", "Out", "Dst")])
    snapshot = next(text for path, text in gen.render().items() if path.startswith("snapshots/"))
    assert "unique_key=['Company', 'CustNo']" in snapshot
    model = model_of(gen, "DimCustomer")
    assert sorted(model.tests) == [("Company", "not_null"), ("CustNo", "not_null")]  # neither column is unique by itself
    assert any("the combination (Company, CustNo)" in note for note in model.notes)


# ---- destinations, disabled tasks
def test_a_destination_that_names_no_table_is_manual_work_and_says_so():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    unnamed = flow_component("Dst", "destination", {"SqlCommand": "insert into dw.T values (?, ?)"}, ins=["k", "v"])
    unnamed.in_lineage = [("Dst.in.k", "k", "Src.out.k", {})]
    packages, result, gen = estate(source, unnamed, edges=[("Src", "Out", "Dst")])
    assert [(i["kind"], i["mode"]) for i in result["items"] if i["item"] == "Dst"] == [("destination_unnamed", "manual")]
    assert gen.models == []
    assert {row["target_table"] for row in collineage.column_lineage(packages)} == {"(the destination names no table)"}


DISABLED = """<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask"
  DTS:refId="Package" DTS:ObjectName="P" DTS:ExecutableType="Microsoft.Package"><DTS:Executables>
  <DTS:Executable DTS:refId="Package\\Old" DTS:ObjectName="Old load" DTS:ExecutableType="Microsoft.ExecuteSQLTask" {old}>{old_property}
    <DTS:ObjectData><SQLTask:SqlTaskData SQLTask:SqlStatementSource="insert into dw.Old (k) select k from stg.S" /></DTS:ObjectData></DTS:Executable>
  <DTS:Executable DTS:refId="Package\\Box" DTS:ObjectName="Box" DTS:ExecutableType="STOCK:SEQUENCE" DTS:Disabled="True"><DTS:Executables>
    <DTS:Executable DTS:refId="Package\\Box\\In" DTS:ObjectName="Inside" DTS:ExecutableType="Microsoft.ExecuteSQLTask">
      <DTS:ObjectData><SQLTask:SqlTaskData SQLTask:SqlStatementSource="insert into dw.Boxed (k) select k from stg.S" /></DTS:ObjectData></DTS:Executable>
  </DTS:Executables></DTS:Executable>
  <DTS:Executable DTS:refId="Package\\New" DTS:ObjectName="New load" DTS:ExecutableType="Microsoft.ExecuteSQLTask">
    <DTS:ObjectData><SQLTask:SqlTaskData SQLTask:SqlStatementSource="insert into dw.New (k) select k from stg.S" /></DTS:ObjectData></DTS:Executable>
</DTS:Executables></DTS:Executable>"""


@pytest.mark.parametrize("old,old_property", [('DTS:Disabled="True"', ""), ("", '<DTS:Property DTS:Name="Disabled">-1</DTS:Property>')])
def test_a_disabled_task_and_everything_in_a_disabled_container_is_listed_and_not_converted(tmp_path, old, old_property):
    (tmp_path / "p.dtsx").write_text(DISABLED.format(old=old, old_property=old_property), encoding="utf-8")
    packages = parse_folder(tmp_path)
    assert [(task.name, task.disabled) for task in packages[0].tasks] == [("Old load", True), ("Box", True), ("Inside", True), ("New load", False)]
    result = assess(packages)
    assert [(i["item"], i["kind"], i["mode"], i["points"]) for i in result["items"] if i["kind"] == "disabled"] == [
        ("Old load", "disabled", "dropped", 0), ("Box", "disabled", "dropped", 0), ("Inside", "disabled", "dropped", 0)]
    gen = Generator(packages, result, "duckdb").run()
    assert [m.table for m in gen.models] == ["unknown.dw.New"]
    assert {row["target_table"] for row in collineage.column_lineage(packages)} == {"unknown.dw.New"}


# ---- lookups that must match, parameters, joins
def test_a_lookup_that_must_match_and_gets_no_test_says_so_and_is_not_automatic():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    lookup = Component("Lk", "Lk", "lookup", "", {"OpenRowset": "[ref].[Country]"}, "DWH", [("k", {"JoinToReferenceColumn": "code"}), ("v", {})],
                       [Output("Lookup Match Output", {}, [("name", "wstr", {"CopyFromReferenceColumn": "name"})], disposition="FailComponent")])
    _p, _r, gen = estate(source, lookup, destination("Dst", "T", ("k", "v", "name")), edges=[("Src", "Out", "Lk"), ("Lk", "Lookup Match Output", "Dst")])
    model = model_of(gen, "T")
    assert model.rank == 1 and model.tests == [] and any("failed the package when a row found no match" in note for note in model.notes)


def test_a_source_query_with_a_parameter_is_not_automatic():
    source = flow_component("Src", "source", {"SqlCommand": "select k, v from stg.S where k > ?"}, **SOURCE)
    plain = flow_component("Src", "source", {"SqlCommand": "select k, v from stg.S"}, **SOURCE)
    for component, rank in ((source, 1), (plain, 0)):
        _p, _r, gen = estate(component, destination("Dst", "T"), edges=[("Src", "Out", "Dst")])
        assert model_of(gen, "T").rank == rank


def test_a_derived_column_without_an_expression_is_manual_work():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    derived = Component("Der", "Der", "derived", "", {}, None, [("k", {}), ("v", {})], [Output("Out", {}, [("extra", "i4", {})])])
    _p, _r, gen = estate(source, derived, destination("Dst", "T", ("k", "v", "extra")), edges=[("Src", "Out", "Der"), ("Der", "Out", "Dst")])
    model = model_of(gen, "T")
    assert model.rank == 2 and any("derived column extra in 'Der' has no expression" in note for note in model.notes)


def test_a_merge_join_type_the_tool_does_not_know_is_not_written_as_an_inner_join_without_saying_so():
    from test_outputs import merge_join_model
    join, (_gen, model) = merge_join_model()
    assert join.merge_join.join_type == "left" and model.rank == 1
    join.props["JoinType"] = "7"
    assert join.merge_join.join_type == ""
    del join.props["JoinType"]
    assert join.merge_join.join_type == "inner"  # the SSIS default when the package states none


def test_a_reject_file_fed_by_an_error_output_says_what_its_test_cannot_know():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    source.error_outputs = ["Errors"]
    rejects = Component("Rej", "Rejected rows", "file_destination", "", {}, "RejectFile", [("k", {})], [])
    _p, _r, gen = estate(source, destination("Dst", "T"), rejects, edges=[("Src", "Out", "Dst"), ("Src", "Errors", "Rej")])
    test = next(text for path, text in gen.render().items() if path.startswith("tests/"))
    assert "-- TODO rows that 'Src' failed on at run time" in test and "where 1 = 0" in test

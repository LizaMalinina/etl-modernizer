"""Tests for behaviour that could be broken without any test noticing.

An audit broke the code in 22 places, one line at a time; 11 of the breaks passed the suite.
Each test here fails on one of those (issue 29). The split's NULL handling and the lookup's
error output are covered in test_wrong_automatic.py.
"""
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from test_outputs import flow_component, merge_join_model
from test_wrong_automatic import destination, estate, model_of, sql_of

from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import (
    Component,
    Connection,
    Output,
    Package,
    Task,
    _apply_access_mode,
    _component,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = {"outs": [("k", {}), ("v", {})]}


def test_a_component_the_tool_does_not_know_is_manual_work_never_automatic():
    """The headline rule of the tool."""
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    for kind in ("unknown", "custom_component", "script_component", "some_future_kind"):
        mystery = Component("X", "X", kind, "Vendor.Thing", {}, None, [("k", {}), ("v", {})], [Output("Out", {}, [])])
        _p, result, gen = estate(source, mystery, destination("Dst", "T"), edges=[("Src", "Out", "X"), ("X", "Out", "Dst")])
        item = next(i for i in result["items"] if i["item"] == "X")
        assert item["mode"] == "manual" and item["points"] >= 4, kind
        model = model_of(gen, "T")
        assert model.rank == 2 and any("could not be converted" in note for note in model.notes), kind


def test_a_lookup_on_a_table_the_estate_loads_gets_a_relationships_test():
    dim_source = flow_component("DimSrc", "source", {"OpenRowset": "[stg].[Country]"}, outs=[("code", {}), ("name", {})])
    dim = flow_component("DimDst", "destination", {"OpenRowset": "[dw].[DimCountry]"}, ins=["code", "name"], col_map=[("code", "code", "i4"), ("name", "name", "wstr")])
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)

    def lookup(disposition):
        return Component("Lk", "Lk", "lookup", "", {"OpenRowset": "[dw].[DimCountry]"}, "DWH", [("k", {"JoinToReferenceColumn": "code"}), ("v", {})],
                         [Output("Lookup Match Output", {}, [("name", "wstr", {"CopyFromReferenceColumn": "name"})], disposition=disposition)])
    edges = [("DimSrc", "Out", "DimDst"), ("Src", "Out", "Lk"), ("Lk", "Lookup Match Output", "Dst")]
    for disposition, expected in (("FailComponent", {"relationships": {"arguments": {"to": "ref('dim_country')", "field": "code"}}}),
                                  ("IgnoreFailure", {"relationships": {"arguments": {"to": "ref('dim_country')", "field": "code"}, "config": {"severity": "warn"}}})):
        _p, _r, gen = estate(dim_source, dim, source, lookup(disposition), destination("Dst", "FactT", ("k", "v", "name")), edges=edges)
        assert model_of(gen, "FactT").tests == [("k", expected)]


def test_a_lookup_whose_unmatched_rows_leave_through_the_error_output_keeps_matched_rows_only():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    lookup = Component("Lk", "Lk", "lookup", "", {"OpenRowset": "[ref].[Country]"}, "DWH", [("k", {"JoinToReferenceColumn": "code"}), ("v", {})],
                       [Output("Lookup Match Output", {}, [("name", "wstr", {"CopyFromReferenceColumn": "name"})], disposition="RedirectRow")])
    _p, _r, gen = estate(source, lookup, destination("Dst", "T", ("k", "v", "name")), edges=[("Src", "Out", "Lk"), ("Lk", "Lookup Match Output", "Dst")])
    model = model_of(gen, "T")
    assert "inner join" in sql_of(model) and "left join" not in sql_of(model)
    assert any("sent unmatched rows to its error output" in note for note in model.notes)


AGGREGATE = """<component refId="P\\F\\Agg" componentClassID="Microsoft.Aggregate" name="Agg"><properties/>
  <inputs><input name="In"><inputColumns><inputColumn refId="P\\F\\Agg.Inputs[In].Columns[v]" cachedName="v" lineageId="x"/></inputColumns></input></inputs>
  <outputs><output name="Out"><outputColumns>{columns}</outputColumns></output></outputs></component>"""


def test_every_aggregation_code_becomes_its_own_sql_function():
    codes = {"0": "group by", "1": "count", "2": "count all", "3": "count distinct", "4": "sum", "5": "avg", "6": "min", "7": "max"}
    columns = "".join(f'<outputColumn name="c{code}" dataType="i4"><properties><property name="AggregationColumnId">#{{P\\F\\Agg.Inputs[In].Columns[v]}}</property>'
                      f'<property name="AggregationType">{code}</property></properties></outputColumn>' for code in codes)
    aggregate = _component(ET.fromstring(AGGREGATE.format(columns=columns)))
    assert [(a.column, a.function) for a in aggregate.aggregations] == [(f"c{code}", function) for code, function in codes.items()]
    aggregate.ref = "Agg"
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, **SOURCE)
    names = [f"c{code}" for code in codes]
    _p, _r, gen = estate(source, aggregate, destination("Dst", "T", names), edges=[("Src", "Out", "Agg"), ("Agg", "Out", "Dst")])
    sql = " ".join(sql_of(model_of(gen, "T")).split())
    assert "select v as c0, count(v) as c1, count(*) as c2, count(distinct v) as c3, sum(v) as c4, avg(v) as c5, min(v) as c6, max(v) as c7 from src group by v" in sql


def test_a_merge_join_needs_every_key_position_and_a_descending_key_is_a_key():
    join, (_gen, model) = merge_join_model()
    assert join.merge_join.keys == (("CustomerID", "CustomerID"),) and model.rank == 1
    join.props["NumKeyColumns"] = "2"  # two key columns, and the package states the position of one
    assert join.merge_join.keys == ()
    join.props["NumKeyColumns"] = "1"
    for index, (ref, name, lineage_id, facts) in enumerate(join.in_lineage):
        if facts.get("sortKeyPosition") == "1":
            join.in_lineage[index] = (ref, name, lineage_id, {**facts, "sortKeyPosition": "-1"})  # sorted descending
    assert join.merge_join.keys == (("CustomerID", "CustomerID"),)


def test_the_access_mode_decides_between_a_table_and_a_query_whatever_else_the_package_still_holds():
    def source(mode):
        return Component("S", "S", "source", "", {"AccessMode": mode, "OpenRowset": "[dbo].[T]", "SqlCommand": "select 1 as stale"}, None, [], [])
    table_mode, query_mode = source("0"), source("2")
    _apply_access_mode(table_mode, {})
    _apply_access_mode(query_mode, {})
    assert (table_mode.query, table_mode.table_name) == ("", "[dbo].[T]")  # the query is left over from an earlier edit
    assert (query_mode.query, query_mode.table_name) == ("select 1 as stale", "")
    from_variable = Component("S", "S", "source", "", {"AccessMode": "1", "OpenRowsetVariable": "User::T"}, None, [], [])
    _apply_access_mode(from_variable, {"User::T": "[dbo].[FromVariable]"})
    assert from_variable.table_name == "[dbo].[FromVariable]" and "comes from variable User::T at run time" in from_variable.dynamic


@pytest.mark.parametrize("code,duckdb_type,fabric_type", [
    ("i1", "SMALLINT", "SMALLINT"), ("i2", "SMALLINT", "SMALLINT"), ("i4", "INT", "INT"), ("i8", "BIGINT", "BIGINT"),
    ("r4", "DOUBLE", "FLOAT"), ("r8", "DOUBLE", "FLOAT"), ("bool", "BOOLEAN", "BIT"), ("dbDate", "DATE", "DATE"),
    ("dbTimeStamp", "TIMESTAMP", "DATETIME2(6)"), ("cy", "DECIMAL(19, 4)", "DECIMAL(19, 4)"), ("wstr", "TEXT", "VARCHAR(MAX)"),
])
def test_each_ssis_type_code_has_its_own_target_type(code, duckdb_type, fabric_type):
    for target, expected in (("duckdb", duckdb_type), ("fabric", fabric_type)):
        assert Generator([], {"writers": [], "edges": []}, target).sqltype(code) == expected


def scd_estate():
    source = flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, outs=[("id", {}), ("name", {}), ("city", {}), ("born", {})])
    scd = Component("SCD", "SCD", "scd", "", {}, None, [("id", {"ColumnType": "1"}), ("name", {"ColumnType": "2"}), ("city", {"ColumnType": "3"}), ("born", {"ColumnType": "4"})],
                    [Output("Out", {}, [])])
    return estate(source, scd, destination("Dst", "DimPerson", ("id", "name", "city", "born")), edges=[("Src", "Out", "SCD"), ("SCD", "Out", "Dst")])


def test_the_snapshot_tracks_exactly_the_columns_the_package_keeps_history_for():
    _p, _r, gen = scd_estate()
    snapshot = next(text for path, text in gen.render().items() if path.startswith("snapshots/"))
    assert "unique_key='id'" in snapshot and "check_cols=['city']" in snapshot  # not the overwritten name, not the fixed birth date
    assert sorted(model_of(gen, "DimPerson").tests) == [("id", "not_null"), ("id", "unique")]


def test_a_model_with_a_generated_key_column_is_never_automatic():
    dim = "INSERT INTO dw.DimCustomer (CustomerID, Name) SELECT s.CustomerID, s.Name FROM stg.C AS s WHERE NOT EXISTS (SELECT 1 FROM dw.DimCustomer AS t WHERE t.CustomerID = s.CustomerID)"
    fact = "INSERT INTO dw.FactSales (CustomerKey, Amount) SELECT d.CustomerKey, s.Amount FROM stg.Sales AS s JOIN dw.DimCustomer AS d ON d.CustomerID = s.CustomerID"
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")},
                        [Task("t1", "Dim", "sql", "", sql=dim, connection="DWH"), Task("t2", "Fact", "sql", "", sql=fact, connection="DWH")], [])]
    model = next(m for m in Generator(packages, assess(packages), "duckdb").run().models if m.name == "dim_customer")
    assert len(model.gap_cols) == 1 and model.rank >= 1 and any("old integer keys will not match" in note for note in model.notes)


def test_the_output_is_the_same_in_another_process_with_another_hash_seed(tmp_path):
    """Set and dictionary order must not reach a file. One process cannot see that: the seed is fixed when it starts."""
    outputs = []
    for seed in ("1", "987654"):
        out = tmp_path / seed
        environment = {**os.environ, "PYTHONHASHSEED": seed, "SOURCE_DATE_EPOCH": "1767225600"}
        subprocess.run([sys.executable, "-m", "modernizer", "assess", str(ROOT / "tests" / "fixtures" / "real"), "--out", str(out), "--target", "tsql"],
                       check=True, capture_output=True, env=environment, cwd=tmp_path)
        outputs.append({p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()})
    assert outputs[0] == outputs[1] and len(outputs[0]) > 100

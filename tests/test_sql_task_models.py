"""Models built from Execute SQL tasks keep the statement's logic or say what they left out (issue 26)."""
import duckdb

from modernizer import collineage
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import Connection, Package, Task


def sql_estate(sql, target="duckdb"):
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Load", "sql", "", sql=sql, connection="DWH")], [])]
    result = assess(packages)
    return packages, result, Generator(packages, result, target).run()


def run(model, tables):
    """Run the model's SQL in DuckDB with staging models replaced by tables."""
    import re
    sql = re.sub(r"\{\{ ref\('([^']+)'\) \}\}", r"\1", model.ctes[0][1])
    with duckdb.connect() as db:
        for name, (columns, rows) in tables.items():
            db.execute(f"create table {name} ({columns})")
            db.executemany(f"insert into {name} values ({', '.join('?' * len(rows[0]))})", rows)
        return sorted(db.execute(sql).fetchall())


def lineage(packages):
    return {row["target_column"]: (row["kind"], row["sources"]) for row in collineage.column_lineage(packages)}


def test_a_cte_in_front_of_an_insert_stays_in_the_model_and_in_the_lineage():
    packages, result, gen = sql_estate("WITH c AS (SELECT k, SUM(v) AS v FROM stg.S GROUP BY k) INSERT INTO dw.Agg (k, v) SELECT k, v FROM c")
    model = gen.models[0]
    assert run(model, {"stg_dwh_stg__s": ("k int, v int", [(1, 10), (1, 5), (2, 1)])}) == [(1, 15), (2, 1)]
    assert set(gen.staging.values()) == {"stg_dwh_stg__s"}  # the CTE is not taken for a source table
    assert [(e["src"], e["dst"]) for e in result["edges"]] == [("DWH.stg.S", "DWH.dw.Agg")]
    assert lineage(packages) == {"k": ("copied", ["DWH.stg.S.k"]), "v": ("derived", ["DWH.stg.S.v"])}  # a sum is not a copy


MERGE = """MERGE dw.P AS t USING (SELECT code, nm, price FROM stg.P) AS s ON t.ProductCode = s.code
WHEN MATCHED {condition} THEN UPDATE SET t.Price = s.price, t.ProductName = {updated_name}
WHEN NOT MATCHED THEN INSERT (ProductCode, ProductName, Price, LoadDate) VALUES (s.code, UPPER(s.nm), s.price, GETDATE())
{delete};"""


def test_a_merge_becomes_its_insert_branch_with_the_target_column_names():
    _p, _r, gen = sql_estate(MERGE.format(condition="", updated_name="UPPER(s.nm)", delete=""))
    model = gen.models[0]
    rows = run(model, {"stg_dwh_stg__p": ("code int, nm varchar, price int", [(1, "ab", 7)])})
    assert [row[:3] for row in rows] == [(1, "AB", 7)] and model.cols == ["ProductCode", "ProductName", "Price", "LoadDate"]
    assert model.config == {"materialized": "incremental", "unique_key": ["ProductCode"]} and model.rank == 1
    assert any("the UPDATE branch leaves LoadDate as first inserted" in note for note in model.notes)


def test_a_merge_that_does_more_than_the_model_can_is_manual_work_and_says_what():
    _p, _r, gen = sql_estate(MERGE.format(condition="AND t.Price <> s.price", updated_name="LOWER(s.nm)", delete="WHEN NOT MATCHED BY SOURCE THEN DELETE"))
    model, notes = gen.models[0], " | ".join(gen.models[0].notes)
    assert model.rank == 2
    assert "sets ProductName to something else than the INSERT branch" in notes
    assert "only applies when t.Price <> s.price" in notes
    assert "deletes rows that are missing from the source" in notes


def test_a_merge_without_an_insert_branch_is_manual_work():
    _p, _r, gen = sql_estate("MERGE dw.P AS t USING stg.P AS s ON t.Code = s.Code WHEN MATCHED THEN UPDATE SET t.Name = s.Name;")
    assert gen.models[0].rank == 2 and any("no INSERT branch with a column list" in note for note in gen.models[0].notes)


def test_only_a_plain_new_key_check_becomes_an_incremental_model():
    new_keys = "INSERT INTO dw.D (k, v) SELECT s.k, s.v FROM stg.S AS s WHERE NOT EXISTS (SELECT 1 FROM dw.D AS t WHERE t.k = s.k{more})"
    _p, _r, gen = sql_estate(new_keys.format(more=""))
    assert gen.models[0].config == {"materialized": "incremental", "unique_key": ["k"]} and "NOT EXISTS" not in gen.models[0].ctes[0][1].upper()
    _p, _r, gen = sql_estate(new_keys.format(more=" AND t.IsCurrent = 1"))  # "no current row for this key" is another rule
    model = gen.models[0]
    assert model.config == {"materialized": "table"} and "IsCurrent = 1" in model.ctes[0][1] and model.rank == 2


def test_a_temporary_table_or_a_table_function_makes_the_model_manual_work():
    _p, result, gen = sql_estate("INSERT INTO dw.T (k) SELECT k FROM #t")
    assert gen.models[0].rank == 2 and any("reads temporary table #t" in note for note in gen.models[0].notes)
    assert result["edges"] == [] and not gen.staging  # a temporary table is not a source of the estate
    _p, result, gen = sql_estate("INSERT INTO dw.T (k) SELECT f.k FROM dbo.fn_rows(1) AS f")
    assert gen.models[0].rank == 2 and any("reads the result of function" in note for note in gen.models[0].notes)


def test_an_insert_without_a_column_list_is_reported_by_position():
    packages, _r, gen = sql_estate("INSERT INTO dw.T SELECT s.x AS foo, s.y, GETDATE() FROM stg.S AS s")
    assert lineage(packages) == {"(column 1)": ("copied", ["DWH.stg.S.x"]), "(column 2)": ("copied", ["DWH.stg.S.y"]), "(column 3)": ("generated", [])}
    notes = [row["note"] for row in collineage.column_lineage(packages)]
    assert "the query calls this value foo" in notes[0] and "fills the table by position" in notes[2]
    assert any("names no columns and fills the table by position" in note for note in gen.models[0].notes)


def test_a_statement_that_writes_to_a_temporary_table_or_a_table_variable_makes_no_model_of_it():
    """The type checker pointed at this: such a table was taken for a table of the estate called dbo.t."""
    for working_table, declaration in (("#t", ""), ("@t", "DECLARE @t TABLE (k int); ")):
        sql = f"{declaration}INSERT INTO {working_table} (k) SELECT k FROM dbo.X; UPDATE {working_table} SET k = 1; INSERT INTO dw.T (k) SELECT k FROM {working_table}"
        packages, result, gen = sql_estate(sql)
        assert [(m.table, m.rank) for m in gen.models] == [("DWH.dw.T", 2)]  # no model for the working table
        assert result["edges"] == [] and not gen.staging
        assert [(i["kind"], i["mode"]) for i in result["items"] if i["kind"] == "sql_temp"] == [("sql_temp", "manual")] * 2
        assert [row["target_table"] for row in collineage.column_lineage(packages)] == ["DWH.dw.T"]
    for sql in ("SELECT k INTO #a FROM dbo.X", "MERGE #m AS t USING dbo.X AS s ON t.k = s.k WHEN NOT MATCHED THEN INSERT (k) VALUES (s.k);", "DELETE FROM @t"):
        _packages, result, gen = sql_estate(sql)
        assert gen.models == [] and [i["kind"] for i in result["items"]] == ["sql_temp"]

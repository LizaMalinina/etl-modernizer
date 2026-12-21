"""Reconciliation query pairs: generated for every model, runnable, and able to detect a difference."""
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
import sqlglot

from modernizer import reconcile
from modernizer.assess import assess
from modernizer.cli import main
from modernizer.dbtgen import Generator, Model
from modernizer.dtsx import parse_folder

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = [("CustomerId", "i4"), ("Full Name", "wstr"), ("Amount", "numeric"), ("OrderDate", "dbTimeStamp"), ("Payload", "bytes")]


def run_pair(con, old_table_sql, new_table_sql):
    """Create the old table and the new model in DuckDB and run both queries of the pair."""
    con.execute("create schema if not exists dw")
    con.execute(f"create or replace table dw.Orders as {old_table_sql}")
    con.execute(f"create or replace table orders_model as {new_table_sql}")
    # the old side is T-SQL for SQL Server; there is no SQL Server here, so run its DuckDB transpilation
    old_sql = reconcile.old_query("unknown.dw.Orders", COLUMNS)
    old = dict(con.execute(sqlglot.transpile(old_sql, read="tsql", write="duckdb")[0]).fetchall())
    new_sql = reconcile.new_query("orders_model", COLUMNS, "duckdb").replace("{{ ref('orders_model') }}", "orders_model")
    new = dict(con.execute(new_sql).fetchall())
    return old, new


ROWS = """select * from (values
    (1, 'Ann Lee ', 10.50, timestamp '2024-01-05 10:00:00', 'a'::blob),
    (2, 'Bo', 20.25, timestamp '2024-03-01 00:00:00', null),
    (3, null, null, null, 'c'::blob)
) as t("CustomerId", "Full Name", "Amount", "OrderDate", "Payload")"""


def test_equal_tables_reconcile():
    old, new = run_pair(duckdb.connect(), ROWS, ROWS)
    assert old["row_count"] == "3" and old["Amount.sum"] == "30.7500"
    assert old["Full Name.total_length"] == "10"  # trailing space counted
    assert old["OrderDate.first_day"] == "2024-01-05" and "Payload.non_null" in old
    assert set(old) == set(new)
    assert reconcile.diff(old, new) == []


def test_a_changed_value_and_a_lost_row_are_detected():
    old, new = run_pair(duckdb.connect(), ROWS, ROWS.replace("20.25", "20.26"))
    assert [d[0] for d in reconcile.diff(old, new)] == ["Amount.sum"]
    assert reconcile.diff(old, new, tolerance=Decimal("0.01")) == []
    old, new = run_pair(duckdb.connect(), ROWS, f"select * from ({ROWS}) as kept where \"CustomerId\" < 3")
    differing = [d[0] for d in reconcile.diff(old, new)]
    assert "row_count" in differing and "CustomerId.non_null" in differing


def test_diff_ignores_number_formatting_and_reports_missing_checks():
    assert reconcile.diff({"a.sum": "12.5000", "n": "NULL"}, {"a.sum": "12.5", "n": ""}) == []
    assert reconcile.diff({"a.sum": "1"}, {}) == [("a.sum", "1", "<missing>")]


@pytest.mark.parametrize("dialect", ["fabric", "snowflake", "duckdb", "databricks", "bigquery", "postgres"])
def test_a_pair_is_written_for_every_model(tmp_path, dialect):
    pk = parse_folder(ROOT / "samples" / "ssis")
    gen = Generator(pk, assess(pk), dialect).run()
    gen.write(tmp_path / "dbt_project")
    rows = reconcile.write(gen, tmp_path / "dbt_project", tmp_path / "reconciliation")
    assert len(rows) == len(gen.models) > 0
    for m in gen.models:
        old = (tmp_path / "reconciliation" / "old" / f"{m.name}.sql").read_text(encoding="utf-8")
        new = (tmp_path / "dbt_project" / "analyses" / "reconciliation" / f"reconcile_{m.name}.sql").read_text(encoding="utf-8")
        assert "'row_count'" in old and "'row_count'" in new
        assert "{{ ref('%s') }}" % m.name in new and "zzref" not in new
        schema, table = m.table.split(".", 2)[1:]
        assert f"[{schema}].[{table}]" in old
    assert (tmp_path / "reconciliation" / "RUNBOOK.md").read_text(encoding="utf-8").startswith("# Reconciliation runbook")
    assert (tmp_path / "reconciliation" / "models.csv").exists()


def test_real_package_pairs_use_the_old_table_column_names(tmp_path):
    real = ROOT / "tests" / "fixtures" / "real" / "sql-server-samples"
    pk = parse_folder(real)
    gen = Generator(pk, assess(pk), "duckdb").run()
    gen.write(tmp_path / "p")
    reconcile.write(gen, tmp_path / "p", tmp_path / "r")
    old = (tmp_path / "r" / "old" / "int_city_staging.sql").read_text(encoding="utf-8")
    assert "[WideWorldImportersDW].[Integration].[City_Staging]" in old and "[WWI City ID]" in old
    assert "WWI City ID.sum" in old  # typed from the destination's metadata, so numbers get a sum
    new = (tmp_path / "p" / "analyses" / "reconciliation" / "reconcile_int_city_staging.sql").read_text(encoding="utf-8")
    assert '"WWI City ID"' in new


def test_reconcile_diff_command(tmp_path, capsys):
    (tmp_path / "old.csv").write_text("check_name,check_value\nrow_count,10\nAmount.sum,5.00\n", encoding="utf-8")
    (tmp_path / "same.csv").write_text("row_count,10\nAmount.sum,5\n", encoding="utf-8")
    (tmp_path / "bad.csv").write_text("row_count,9\nAmount.sum,5\n", encoding="utf-8")
    main(["reconcile-diff", str(tmp_path / "old.csv"), str(tmp_path / "same.csv")])
    assert "0 difference(s)" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        main(["reconcile-diff", str(tmp_path / "old.csv"), str(tmp_path / "bad.csv")])
    assert e.value.code == 1 and "DIFF row_count: old=10 new=9" in capsys.readouterr().out


def test_reconcile_queries_command_works_without_a_package(tmp_path, capsys):
    """The pair can be generated for any two tables, then run and compared."""
    main(["reconcile-queries", "--old-table", "dw.Orders", "--new-table", "orders_model", "--target", "duckdb", "--out", str(tmp_path),
          "--columns", "CustomerId:numeric, Full Name:text, Amount:numeric, OrderDate:date, Payload"])
    assert "5 columns" in capsys.readouterr().out
    con = duckdb.connect()
    con.execute("create schema dw")
    con.execute(f"create table dw.Orders as {ROWS}")
    con.execute(f"create table orders_model as {ROWS}")
    old = dict(con.execute(sqlglot.transpile((tmp_path / "old.sql").read_text(encoding="utf-8"), read="tsql", write="duckdb")[0]).fetchall())
    new = dict(con.execute((tmp_path / "new.sql").read_text(encoding="utf-8")).fetchall())
    assert old["Amount.sum"] == "30.7500" and "Payload.non_null" in old and reconcile.diff(old, new) == []


def test_column_spec_is_validated():
    assert reconcile.parse_columns("a:numeric, b c:text, d") == [("a", "numeric"), ("b c", "text"), ("d", "other")]
    with pytest.raises(ValueError):
        reconcile.parse_columns("a:money")


def test_column_classes_are_inferred_for_sql_models_without_guessing():
    known = {"dwh.stg.orders": {"orderid": "numeric", "customer": "text", "orderdate": "date"}}
    tree = sqlglot.parse_one(
        "SELECT o.OrderID, o.Customer AS CustomerName, o.OrderDate, SUM(o.Amount) AS Total, dbo.fn_shout(o.Customer) AS Shouted, "
        "CAST(o.Flag AS varchar(5)) AS FlagText, 1 AS One, o.Unknown FROM stg.Orders AS o GROUP BY o.OrderID", read="tsql")
    got = reconcile.infer_select_classes(tree, "DWH", known)
    assert got == {"OrderID": "numeric", "CustomerName": "text", "OrderDate": "date", "Total": "numeric", "FlagText": "text", "One": "numeric"}
    cols, basis = reconcile.model_columns(Model("m", "marts", "P", "t", "DWH.dw.Orders", cols=["OrderID", "Shouted"], col_types=got))
    assert cols == [("OrderID", "numeric"), ("Shouted", "")] and "1 of 2" in basis
    assert "OrderID.sum" in reconcile.old_query("DWH.dw.Orders", cols) and "Shouted.sum" not in reconcile.old_query("DWH.dw.Orders", cols)


DDL = """USE [DWH]
GO
CREATE TABLE [dw].[FactSales] (
    [SaleKey] BIGINT IDENTITY(1,1) NOT NULL,
    [Amount] DECIMAL(18, 2) NULL,
    [Label] NVARCHAR(50) NULL,
    [SoldOn] DATETIME2(7) NOT NULL,
    [Flag] BIT NULL,
    CONSTRAINT [PK_FactSales] PRIMARY KEY CLUSTERED ([SaleKey])
)
GO
this batch is not sql at all (
GO
CREATE TABLE stg.Sales (Id INT, Amt MONEY, Note NTEXT, Sold SMALLDATETIME)
"""


def test_column_classes_are_read_from_create_table_scripts(tmp_path):
    (tmp_path / "tables.sql").write_text(DDL, encoding="utf-8")
    (tmp_path / "other.sql").write_text("CREATE TABLE Archive.dbo.Old (Id INT)", encoding="utf-8")
    tables, unread = reconcile.classes_from_ddl(tmp_path)
    assert unread == 1  # counted, not guessed at
    assert tables["DWH.dw.FactSales"] == {"salekey": "numeric", "amount": "numeric", "label": "text", "soldon": "date"}  # bit has no class
    assert tables["DWH.stg.Sales"] == {"id": "numeric", "amt": "numeric", "note": "text", "sold": "date"}  # USE applies until the file ends
    assert tables["Archive.dbo.Old"] == {"id": "numeric"}
    assert reconcile.classes_from_ddl(tmp_path / "other.sql")[0] == {"Archive.dbo.Old": {"id": "numeric"}}


def sql_model(tmp_path, sql, ddl=None):
    from modernizer.assess import assess
    from modernizer.dbtgen import Generator, Model
    from modernizer.dtsx import Connection, Package, Task
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Load", "sql", "", sql=sql, connection="DWH")], [])]
    classes = {}
    if ddl:
        (tmp_path / "ddl.sql").write_text(ddl, encoding="utf-8")
        classes = reconcile.classes_from_ddl(tmp_path / "ddl.sql")[0]
    gen = Generator(packages, assess(packages), "duckdb", classes).run()
    return next(m for m in gen.models if m.folder == "marts")


LOAD = """insert into dw.FactSales (Amount, Label, SoldOn, Qty)
          select s.Amt * 2, upper(s.Note), max(s.Sold), s.Qty from stg.Sales s group by s.Amt, s.Note, s.Qty"""


def test_a_model_built_from_sql_gets_its_column_types_from_the_ddl(tmp_path):
    untyped = dict(reconcile.model_columns(sql_model(tmp_path, LOAD))[0])
    assert untyped == {"Amount": "numeric", "Label": "text", "SoldOn": "", "Qty": ""}  # only what the expressions themselves say
    without_catalog = DDL.replace("USE [DWH]\nGO\n", "")  # the scripts name no catalog: they describe the estate's tables of that name
    for ddl in (DDL, without_catalog):
        columns, basis = reconcile.model_columns(sql_model(tmp_path, LOAD, ddl))
        assert dict(columns) == {"Amount": "numeric", "Label": "text", "SoldOn": "date", "Qty": ""}  # Qty is in neither script
        assert "type known for 3 of 4 columns" in basis


def test_the_target_tables_type_decides_when_the_select_says_otherwise(tmp_path):
    """The old side of a reconciliation reads the table, so a number loaded into a text column is compared as text."""
    model = sql_model(tmp_path, "insert into dw.FactSales (Label) select 42 from stg.Sales", DDL)
    columns, basis = reconcile.model_columns(model)
    assert dict(columns) == {"Label": "text"} and basis == "from the select list; type known for all 1 columns"


def test_types_are_inferred_only_where_the_expression_settles_them():
    import sqlglot
    known = {"dwh.stg.sales": {"amt": "numeric", "note": "text", "sold": "date"}}
    select = sqlglot.parse_one("""select min(s.Sold) as first_sold, coalesce(s.Note, 'n/a') as note, coalesce(s.Amt, 'n/a') as mixed, s.Amt / 2 as half,
                                  s.Sold + 1 as next_day, getdate() as loaded_at, (s.Amt) as amt, left(s.Note, 3) as prefix, s.Unknown as unknown
                                  from stg.Sales s""", read="tsql")
    assert reconcile.infer_select_classes(select, "DWH", known) == {
        "first_sold": "date", "note": "text", "half": "numeric", "loaded_at": "date", "amt": "numeric", "prefix": "text"}
    other = sqlglot.parse_one("select o.Amt from Other.stg.Sales o", read="tsql")  # another database: not the table whose types are known
    assert reconcile.infer_select_classes(other, "DWH", known) == {}

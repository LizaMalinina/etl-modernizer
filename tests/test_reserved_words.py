"""A column whose name is a reserved word on the target is quoted there, and only there (issue 27)."""
import pytest
import sqlglot

from modernizer import reconcile, sqlx, ssisexpr
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import Connection, Package, Task

from test_outputs import flow_component, generated, rows_of


@pytest.mark.parametrize("word,reserved_on", [
    ("window", {"duckdb", "snowflake", "postgres", "bigquery"}), ("offset", {"duckdb", "postgres"}), ("percent", {"tsql", "fabric"}),
    ("schema", {"tsql", "fabric", "snowflake"}), ("pivot", {"tsql", "fabric", "duckdb"}), ("Amount", set()),
])
def test_a_word_is_plain_only_where_the_target_does_not_reserve_it(word, reserved_on):
    targets = ("tsql", "fabric", "duckdb", "snowflake", "postgres", "databricks", "bigquery")
    assert {target for target in targets if not sqlx.is_plain_identifier(word, target)} == reserved_on
    assert sqlx.is_plain_identifier(word) == (not reserved_on)  # without a target, plain means plain everywhere


def test_every_word_duckdb_reserves_is_quoted_for_duckdb():
    """The list in the code is checked against the engine that is installed."""
    import duckdb
    reserved = [row[0] for row in duckdb.sql("select keyword_name from duckdb_keywords() where keyword_category = 'reserved'").fetchall()]
    assert len(reserved) > 50 and not [word for word in reserved if sqlx.is_plain_identifier(word, "duckdb")]


def test_a_flow_with_reserved_column_names_builds_on_duckdb():
    names = ("window", "offset", "pivot", "only")
    gen, model = generated(
        flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, outs=[(name, {}) for name in names]),
        flow_component("Der", "derived", {}, outs=[("total", {"FriendlyExpression": "[window] + [offset]"})], ins=list(names)),
        flow_component("Dst", "destination", {"OpenRowset": "[dw].[FactT]"}, ins=[*names, "total"], col_map=[(name, name, "i4") for name in (*names, "total")]),
        edges=[("Src", "Out", "Der"), ("Der", "Out", "Dst")])
    table = {"stg_dwh_stg__s": (", ".join(f'"{name}" int' for name in names), [(1, 2, 3, 4)])}
    assert rows_of(gen, model, table) == [(1, 2, 3, 4, 3)]


@pytest.mark.parametrize("expression,target,expected", [
    ("[Order] + 1", "fabric", "[Order] + 1"), ("[Order] + 1", "snowflake", '"Order" + 1'),
    ('[User] == "x"', "fabric", "[User] = 'x'"), ('[User] == "x"', "postgres", "\"User\" = 'x'"),  # the column, not the session user
    ("Percent * 2", "fabric", "[Percent] * 2"), ("Percent * 2", "duckdb", "Percent * 2"),  # quoted only where it is reserved
    ("window + 1", "fabric", "window + 1"), ("window + 1", "duckdb", '"window" + 1'),
    ("[Customer No] * 2", "duckdb", '"Customer No" * 2'),
])
def test_a_column_in_an_expression_is_never_read_as_a_keyword(expression, target, expected):
    assert ssisexpr.translate_expr(expression, target) == (expected, True)


def test_a_key_with_a_space_or_a_reserved_name_does_not_break_a_generated_key_column():
    """The dimension's key column is read by the fact and not made by the flow: it is generated as a hash of the business key."""
    dim = "MERGE dw.DimCustomer AS t USING stg.C AS s ON t.[Customer No] = s.[Customer No] WHEN NOT MATCHED THEN INSERT ([Customer No], [Order]) VALUES (s.[Customer No], s.[Order]);"
    fact = "INSERT INTO dw.FactSales (CustomerKey, Amount) SELECT d.CustomerKey, s.Amount FROM stg.Sales AS s JOIN dw.DimCustomer AS d ON d.[Customer No] = s.[Customer No]"
    for target in ("duckdb", "fabric"):
        packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")},
                            [Task("t1", "Dim", "sql", "", sql=dim, connection="DWH"), Task("t2", "Fact", "sql", "", sql=fact, connection="DWH")], [])]
        gen = Generator(packages, assess(packages), target).run()  # raised a parse error before
        gap = next(m for m in gen.models if m.name == "dim_customer").gap_cols
        assert len(gap) == 1 and gap[0].endswith(" as CustomerKey")
        assert ('"Customer No"' if target == "duckdb" else "[Customer No]") in gap[0]
        sqlglot.parse_one(f"select {gap[0]} from t", read="duckdb" if target == "duckdb" else "tsql")


def test_the_reconciliation_query_quotes_for_its_target():
    sql = reconcile.new_query("m", [("window", "numeric"), ("percent", "numeric")], "duckdb")
    assert '"window"' in sql and '"percent"' not in sql
    sql = reconcile.new_query("m", [("window", "numeric"), ("percent", "numeric")], "fabric")
    assert "[percent]" in sql

"""SSIS expression translation: what is translated with confidence and what must stay flagged."""
import duckdb
import pytest

from modernizer import sqlx, ssisexpr

# Functions and casts that occur in the real packages under tests/fixtures/real and in the wider
# corpus (LEFT, SUBSTRING, ISNULL, DATEADD, DATEPART, GETDATE, REPLICATE, FINDSTRING, DT_STR, DT_WSTR, DT_NTEXT).
CONFIDENT = [
    ('(DT_WSTR,50)(FirstName + " " + LastName)', "cast((FirstName || ' ' || LastName) as varchar(50))"),
    ("(DT_STR,3,1252)CountryCode", "cast(CountryCode as varchar(3))"),
    ("(DT_NTEXT)Comment", "cast(Comment as varchar)"),
    ("LEFT(PostalCode, 5)", "left(PostalCode, 5)"),
    ("SUBSTRING([Product Number], 1, 2)", 'substring("Product Number", 1, 2)'),
    ("ISNULL(Color) ? \"N/A\" : Color", "case when (Color is null) then 'N/A' else Color end"),
    ("ISNULL(LEFT(Code, 2))", "(left(Code, 2) is null)"),
    ('DATEADD("Minute", -5, GETDATE())', "(current_timestamp + interval '-5 minute')"),
    ('DATEADD("dd", Offset, OrderDate)', "(OrderDate + (\"Offset\") * interval '1 day')"),
    ('DATEPART("yyyy", OrderDate)', "extract(year from OrderDate)"),
    ('REPLICATE("0", 3) + Code', "repeat('0', 3) || Code"),
    ('FINDSTRING(Email, "@", 1)', "strpos(Email, '@')"),
    ("REPLACENULL(Qty, 0) * UnitPrice", "coalesce(Qty, 0) * UnitPrice"),
    ("Total / 2.0", "Total / 2.0"),
    ("- -Qty", "-(-Qty)"),
    ("LEN(TRIM(Name)) > 0 && !ISNULL(Name)", "length(TRIM(Name)) > 0 and not (Name is null)"),
    ("(DT_NUMERIC,18,2)(Qty * 1.5)", "cast((Qty * 1.5) as numeric(18,2))"),
    ("NULL(DT_I4)", "cast(null as int)"),
    ('"It\'s " + Name', "'It''s ' || Name"),
    ("Qty + 1", "Qty + 1"),
]


@pytest.mark.parametrize("expr,expected", CONFIDENT)
def test_translated_with_confidence(expr, expected):
    sql, ok = ssisexpr.ssis_expr(expr)
    assert (sql, ok) == (expected, True)


FLAGGED = [
    ("@[User::LoadId]", "uses SSIS variable User::LoadId"),
    ("@[$Package::LoadExecutionId]", "uses SSIS variable $Package::LoadExecutionId"),
    ("FirstName + LastName", "'+' between two values of unknown type"),
    ('TOKEN(Path, "/", 2)', "function TOKEN has no verified translation"),
    ('FINDSTRING(Email, "@", 2)', "occurrence other than 1"),
    ("GETUTCDATE()", "check the time zone"),
    ('DATEPART("dw", OrderDate)', "date part 'dw'"),
    ('DATEDIFF("dd", StartDate, EndDate)', "function DATEDIFF has no verified translation"),
    ("(DT_GUID)Id", "cast to DT_GUID has no verified translation"),
    ("Flags & 4", "bitwise operator &"),
    ("Qty / Units", "drops the remainder in SSIS"),
    ("Qty +", "could not be parsed"),
    ("Qty $ 2", "could not be read"),
]


@pytest.mark.parametrize("expr,reason", FLAGGED)
def test_flagged_with_a_reason(expr, reason):
    _sql, ok, reasons = ssisexpr.translate_expr_ex(expr, "duckdb")
    assert not ok and any(reason in r for r in reasons)


def test_variables_become_dbt_vars_but_stay_flagged():
    sql, ok, reasons = ssisexpr.translate_expr_ex("@[User::LoadId] + 1", "fabric")
    assert "{{ var('user_load_id', 'null') }}" in sql and not ok and len(reasons) == 1


@pytest.mark.parametrize("dialect", ["fabric", "snowflake", "duckdb", "databricks", "bigquery", "postgres"])
def test_confident_expressions_rewrite_for_every_target(dialect):
    for expr, _expected in CONFIDENT:
        sql, ok, reasons = ssisexpr.translate_expr_ex(expr, dialect)
        assert ok and sql, (dialect, expr, reasons)


def test_confident_expressions_run_on_duckdb_and_give_the_ssis_result():
    """Execute the translated SQL on one row and compare with what SSIS would return."""
    con = duckdb.connect()
    con.execute("""create table t as select 'Ann' as "FirstName", 'Lee' as "LastName", 'EE' as "CountryCode", 'note' as "Comment",
        '10115-22' as "PostalCode", 'BK-R93' as "Product Number", cast(null as varchar) as "Color", 'A7' as "Code",
        2 as "Offset", date '2024-03-10' as "OrderDate", 'a@b.ee' as "Email", cast(null as int) as "Qty", 2.5 as "UnitPrice", ' Bo ' as "Name" """)
    expected = {
        '(DT_WSTR,50)(FirstName + " " + LastName)': "Ann Lee",
        "LEFT(PostalCode, 5)": "10115",
        "SUBSTRING([Product Number], 1, 2)": "BK",
        'ISNULL(Color) ? "N/A" : Color': "N/A",
        'DATEPART("yyyy", OrderDate)': 2024,
        'REPLICATE("0", 3) + Code': "000A7",
        'FINDSTRING(Email, "@", 1)': 2,
        "REPLACENULL(Qty, 0) * UnitPrice": 0,
        "LEN(TRIM(Name)) > 0 && !ISNULL(Name)": True,
    }
    for expr, want in expected.items():
        sql, ok = ssisexpr.translate_expr(expr, "duckdb")
        assert ok
        assert con.execute(f"select {sql} from t").fetchone()[0] == want, expr
    shifted_sql, ok = ssisexpr.translate_expr('DATEADD("dd", Offset, OrderDate)', "duckdb")
    assert ok and str(con.execute(f"select cast({shifted_sql} as date) from t").fetchone()[0]) == "2024-03-12"


def test_fabric_output_is_t_sql_not_postgres():
    """Confidence is per target: what is emitted for Fabric must be T-SQL, or be flagged."""
    sql, ok = ssisexpr.translate_expr('DATEADD("dd", 1, OrderDate)', "fabric")
    assert ok and "DATEADD(DAY, 1, OrderDate)" in sql and "INTERVAL" not in sql.upper()
    sql, ok = ssisexpr.translate_expr('DATEADD("Minute", -5, GETDATE())', "fabric")
    assert ok and "DATEADD(MINUTE, -5, GETDATE())" in sql.upper()
    sql, ok = ssisexpr.translate_expr('DATEADD("dd", Offset, OrderDate)', "fabric")
    assert ok and "DATEADD(DAY, (Offset), OrderDate)" in sql
    assert ssisexpr.translate_expr("(DT_WSTR,50)Name", "fabric") == ("CAST(Name AS VARCHAR(50))", True)
    assert ssisexpr.translate_expr("(DT_NTEXT)Comment", "fabric") == ("CAST(Comment AS VARCHAR(MAX))", True)
    _sql, ok, why = ssisexpr.translate_expr_ex("Qty > 1 ? TRUE : FALSE", "fabric")
    assert not ok and any("no boolean values" in r for r in why)
    assert ssisexpr.translate_expr_ex("Qty > 1 ? TRUE : FALSE", "duckdb")[1]
    for expr, _expected in CONFIDENT:  # everything else still parses back as T-SQL
        sql, ok, _why = ssisexpr.translate_expr_ex(expr, "fabric")
        if ok:
            import sqlglot
            sqlglot.parse_one(f"select {sql} as x", read="tsql")


def test_type_names_are_rendered_for_the_target():
    assert sqlx.render_type("boolean", "fabric") == "BIT" and sqlx.render_type("varchar", "fabric") == "VARCHAR(MAX)"
    assert sqlx.render_type("timestamp", "fabric").startswith("DATETIME2") and sqlx.render_type("varchar", "duckdb") == "TEXT"
    assert sqlx.render_type("numeric(18,4)", "snowflake").replace(" ", "") in ("DECIMAL(18,4)", "NUMERIC(18,4)")


def test_identifiers_that_need_quotes_are_recognised():
    assert sqlx.is_plain_identifier("OrderID") and sqlx.is_plain_identifier("amount_eur")
    for name in ("From", "Order", "Group", "Line Total", "1st", "Größe"):
        assert not sqlx.is_plain_identifier(name), name

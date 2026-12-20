"""SSIS expression translation: what is translated with confidence and what must stay flagged."""
import duckdb
import pytest

from modernizer import sqlx

# Functions and casts that occur in the real packages under tests/fixtures/real and in the wider
# corpus (LEFT, SUBSTRING, ISNULL, DATEADD, DATEPART, GETDATE, REPLICATE, FINDSTRING, DT_STR, DT_WSTR, DT_NTEXT).
CONFIDENT = [
    ('(DT_WSTR,50)(FirstName + " " + LastName)', "cast((FirstName || ' ' || LastName) as varchar)"),
    ("(DT_STR,3,1252)CountryCode", "cast(CountryCode as varchar)"),
    ("(DT_NTEXT)Comment", "cast(Comment as varchar)"),
    ("LEFT(PostalCode, 5)", "left(PostalCode, 5)"),
    ("SUBSTRING([Product Number], 1, 2)", 'substring("Product Number", 1, 2)'),
    ("ISNULL(Color) ? \"N/A\" : Color", "case when (Color is null) then 'N/A' else Color end"),
    ("ISNULL(LEFT(Code, 2))", "(left(Code, 2) is null)"),
    ('DATEADD("Minute", -5, GETDATE())', "(current_timestamp + interval '-5 minute')"),
    ('DATEADD("dd", Offset, OrderDate)', "(OrderDate + (Offset) * interval '1 day')"),
    ('DATEPART("yyyy", OrderDate)', "extract(year from OrderDate)"),
    ('REPLICATE("0", 3) + Code', "repeat('0', 3) || Code"),
    ('FINDSTRING(Email, "@", 1)', "strpos(Email, '@')"),
    ("REPLACENULL(Qty, 0) * UnitPrice", "coalesce(Qty, 0) * UnitPrice"),
    ("LEN(TRIM(Name)) > 0 && !ISNULL(Name)", "length(TRIM(Name)) > 0 and not (Name is null)"),
    ("(DT_NUMERIC,18,2)(Qty * 1.5)", "cast((Qty * 1.5) as numeric(18,2))"),
    ("NULL(DT_I4)", "cast(null as int)"),
    ('"It\'s " + Name', "'It''s ' || Name"),
    ("Qty + 1", "Qty + 1"),
]


@pytest.mark.parametrize("expr,expected", CONFIDENT)
def test_translated_with_confidence(expr, expected):
    sql, ok = sqlx.ssis_expr(expr)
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
    ("Qty +", "could not be parsed"),
    ("Qty $ 2", "could not be read"),
]


@pytest.mark.parametrize("expr,reason", FLAGGED)
def test_flagged_with_a_reason(expr, reason):
    _sql, ok, reasons = sqlx.translate_expr_ex(expr, "duckdb")
    assert not ok and any(reason in r for r in reasons)


def test_variables_become_dbt_vars_but_stay_flagged():
    sql, ok, reasons = sqlx.translate_expr_ex("@[User::LoadId] + 1", "fabric")
    assert "{{ var('user_load_id', 'null') }}" in sql and not ok and len(reasons) == 1


@pytest.mark.parametrize("dialect", ["fabric", "snowflake", "duckdb", "databricks", "bigquery", "postgres"])
def test_confident_expressions_rewrite_for_every_target(dialect):
    for expr, _expected in CONFIDENT:
        sql, ok, reasons = sqlx.translate_expr_ex(expr, dialect)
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
        sql, ok = sqlx.translate_expr(expr, "duckdb")
        assert ok
        assert con.execute(f"select {sql} from t").fetchone()[0] == want, expr
    shifted_sql, ok = sqlx.translate_expr('DATEADD("dd", Offset, OrderDate)', "duckdb")
    assert ok and str(con.execute(f"select cast({shifted_sql} as date) from t").fetchone()[0]) == "2024-03-12"

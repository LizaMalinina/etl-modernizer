"""Reconciliation queries: does the new dbt model hold the same data as the old table?

For every generated model there is a pair of queries with the same result shape,
one row per check: (check_name, check_value).

  old side   plain T-SQL against the table the SSIS package loaded
  new side   a dbt analysis against the model, in the target dialect

Checks: row count, and per column a "checksum" made of aggregates that give the
same answer on any engine: non-null count, and by type a sum (numbers), distinct
count and total length (text) or first and last day (dates). A hash is not used
on purpose: hash functions and the text form of numbers and dates differ between
SQL Server and the target, so equal data would give different hashes.
"""
from __future__ import annotations

import csv
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import sqlglot
from sqlglot import exp

from . import safetext
from .sqlx import SQL_ERRORS, TableId, _tname, is_plain_identifier, table_id

if TYPE_CHECKING:
    from .dbtgen import Generator, Model

Columns = list[tuple[str, str]]  # the columns to compare: [(name, SSIS type code or check class; "" when it is not known)]
ColumnClasses = dict[str, dict[str, str]]  # table name -> {column in lower case: check class}

NUMERIC = {"i1", "i2", "i4", "i8", "ui1", "ui2", "ui4", "ui8", "r4", "r8", "numeric", "decimal", "cy"}
TEXT = {"str", "wstr"}
DATE = {"dbDate", "dbTimeStamp", "dbTimeStamp2", "date", "dbTimeStampOffset"}


CLASSES = ("numeric", "text", "date", "other")


def type_class(dtype: str) -> str:
    """Check class of a column type: an SSIS type code, or one of the class names themselves."""
    if dtype in CLASSES:
        return dtype
    return "numeric" if dtype in NUMERIC else "text" if dtype in TEXT else "date" if dtype in DATE else "other"


def parse_columns(spec: str) -> Columns:
    """'OrderID:numeric, Customer Name:text, OrderDate:date, Notes' -> [(name, class)]. No class means non-null count only."""
    out = []
    for part in spec.split(","):
        name, _sep, cls = part.strip().rpartition(":") if ":" in part else (part.strip(), "", "other")
        cls = cls.strip().lower() or "other"
        if cls not in CLASSES:
            raise ValueError(f"unknown column class '{cls}' for '{name}': use one of {', '.join(CLASSES)}")
        if name.strip():
            out.append((name.strip(), cls))
    return out


def _tsql_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _checks(column: str, cls: str) -> list[tuple[str, str, str]]:
    """[(check suffix, T-SQL expression, portable expression with {c} for the column)] for one column."""
    out = [("non_null", "count({c})", "count({c})")]
    if cls == "numeric":
        out.append(("sum", "sum(cast({c} as decimal(38, 4)))", "sum(cast({c} as decimal(38, 4)))"))
    elif cls == "text":
        out.append(("distinct", "count(distinct {c})", "count(distinct {c})"))
        # LEN ignores trailing spaces in T-SQL, so count them explicitly on that side
        out.append(("total_length", "sum(cast(len(replace({c}, ' ', '_')) as bigint))", "sum(cast(length({c}) as bigint))"))
    elif cls == "date":
        out.append(("first_day", "min(cast({c} as date))", "min(cast({c} as date))"))
        out.append(("last_day", "max(cast({c} as date))", "max(cast({c} as date))"))
    return [(f"{column}.{suffix}", old, new) for suffix, old, new in out]


def old_query(table: str, columns: Columns) -> str:
    """T-SQL for the old table. table: catalog.schema.table; columns: [(name, dtype)]."""
    parts = list(TableId.parse(table)) if table.count(".") >= 2 else table.split(".")
    if len(parts) == 3 and parts[0] == "unknown":
        parts = parts[1:]
    src = ".".join(_tsql_ident(p) for p in parts)
    parts = [f"select 'row_count' as check_name, cast(count(*) as varchar(60)) as check_value from {src}"]
    for col, dtype in columns:
        for check, old, _new in _checks(col, type_class(dtype)):
            value = old.format(c=_tsql_ident(col))
            value = f"convert(varchar(10), {value}, 23)" if check.endswith(("first_day", "last_day")) else f"cast({value} as varchar(60))"
            parts.append(f"select '{check.replace(chr(39), chr(39) * 2)}', {value} from {src}")
    return "\nunion all\n".join(parts) + "\norder by 1;\n"


def new_query(model: str, columns: Columns, dialect: str, relation: str | None = None) -> str:
    """Query for the new side in the target dialect: a dbt analysis on `model`, or plain SQL on `relation` when given."""
    ref = "zzrefmodelzz"
    parts = [f"select 'row_count' as check_name, cast(count(*) as varchar(60)) as check_value from {ref}"]
    for col, dtype in columns:
        # written for PostgreSQL first and transpiled, so the name must be plain for both
        ident = exp.to_identifier(col, quoted=not (is_plain_identifier(col, "postgres") and is_plain_identifier(col, dialect))).sql(dialect="postgres")
        for check, _old, new in _checks(col, type_class(dtype)):
            literal = check.replace("'", "''")
            parts.append(f"select '{literal}', cast({new.format(c=ident)} as varchar(60)) from {ref}")
    sql = "\nunion all\n".join(sqlglot.transpile(p, read="postgres", write=dialect)[0] for p in parts) + "\norder by 1\n"
    return sql.replace(ref, relation or "{{ ref('%s') }}" % model)


def class_of_sql_type(sql_type: str) -> str:
    """Check class of a SQL type name such as 'decimal(38,6)', 'varchar' or 'timestamp'."""
    t = (sql_type or "").lower()
    if re.match(r"(tiny|small|big)?int|integer|decimal|numeric|double|real|float|(small)?money", t):
        return "numeric"
    if re.match(r"(n)?(var)?char|n?text|string", t):
        return "text"
    if re.match(r"date|timestamp|(small)?datetime", t):
        return "date"
    return ""


def classes_from_ddl(path: str | Path) -> tuple[ColumnClasses, int]:
    """Column classes from CREATE TABLE scripts: ({table name: {column in lower case: class}}, batches not parsed).

    path: a .sql file or a folder of them. A table name is schema.table, or
    catalog.schema.table when the script names the catalog or a USE statement
    precedes the table. Scripts are split on GO; a batch the parser cannot read
    is counted, never guessed at.
    """
    path = Path(path)
    files = [path] if path.is_file() else sorted(path.rglob("*.sql"), key=lambda p: p.as_posix())
    tables: ColumnClasses
    tables, unread = {}, 0
    for file in files:
        catalog = ""
        text = file.read_bytes().decode("utf-8-sig", errors="replace")
        for batch in re.split(r"(?im)^\s*go\s*;?\s*$", text):
            if not batch.strip():
                continue
            try:
                statements = [s for s in sqlglot.parse(batch, read="tsql") if s is not None]
            except SQL_ERRORS:
                unread += 1
                continue
            for statement in statements:
                if isinstance(statement, exp.Use):
                    catalog = statement.this.name
                schema = statement.this if isinstance(statement, exp.Create) else None
                if not isinstance(schema, exp.Schema) or not isinstance(schema.this, exp.Table) or (statement.args.get("kind") or "").upper() != "TABLE":
                    continue
                name = _tname(schema.this)
                name = f"{catalog}.{name}" if catalog and name.count(".") < 2 else name
                columns = {c.name.lower(): class_of_sql_type(c.args["kind"].sql("tsql")) for c in schema.expressions
                           if isinstance(c, exp.ColumnDef) and c.args.get("kind") is not None}
                tables.setdefault(name, {}).update({c: cls for c, cls in columns.items() if cls})
    return tables, unread


def infer_select_classes(select: exp.Expr, catalog: str, known: ColumnClasses) -> dict[str, str]:
    """{output column: check class} for a SELECT, where it can be told without guessing.

    known: {'catalog.schema.table' in lower case: {column in lower case: class}}.
    A column gets a class when it is a plain reference to a column of known
    class, an aggregate that is always numeric, a literal or a cast. Any other
    expression is left without a class.
    """
    sel = select if isinstance(select, exp.Select) else select.find(exp.Select)
    if sel is None:
        return {}
    tables = {(t.alias or t.name).lower(): table_id(catalog, _tname(t)).lower() for t in sel.find_all(exp.Table) if t.name}

    def class_of(inner: exp.Expr) -> str:
        if isinstance(inner, exp.Paren):
            return class_of(inner.this)
        if isinstance(inner, (exp.Sum, exp.Count, exp.Avg, exp.Mul, exp.Div)):
            return "numeric"  # T-SQL multiplies and divides numbers only; + and - also work on dates and strings
        if isinstance(inner, exp.Literal):
            return "text" if inner.is_string else "numeric"
        if isinstance(inner, (exp.Cast, exp.TryCast)):
            return class_of_sql_type(inner.to.sql())
        if isinstance(inner, (exp.Upper, exp.Lower, exp.Trim, exp.Concat, exp.Substring, exp.Left, exp.Right)):
            return "text"
        if isinstance(inner, (exp.CurrentTimestamp, exp.CurrentDate)):
            return "date"
        if isinstance(inner, (exp.Min, exp.Max)):
            return class_of(inner.this)  # the smallest or largest value has the type of the values
        if isinstance(inner, exp.Coalesce):
            found = {class_of(arg) for arg in [inner.this, *inner.expressions]} - {""}
            return found.pop() if len(found) == 1 else ""  # all the arguments that can be told agree
        if isinstance(inner, exp.Column):
            tid = tables.get(inner.table.lower()) if inner.table else (next(iter(tables.values())) if len(tables) == 1 else None)
            return known.get(tid, {}).get(inner.name.lower(), "")  # type: ignore[arg-type]  # tid is None for a column of no known table: None is no key
        return ""

    out: dict[str, str] = {}
    for e in sel.expressions:
        cls = class_of(e.unalias())
        if cls and e.alias_or_name:
            out[e.alias_or_name] = cls
    return out


def model_columns(m: Model) -> tuple[Columns, str]:
    """[(column, dtype)] to compare for a generated model, and how reliable that list is."""
    if m.final_cols:
        return [(ext, m.col_types.get(ext, "")) for _pipe, ext in m.final_cols], "from the destination's column mapping"
    if m.cols:
        types = m.col_types
        typed = sum(1 for c in m.cols if types.get(c))
        if typed == len(m.cols):
            basis = f"from the select list; type known for all {typed} columns"
        elif typed:
            basis = f"from the select list; type known for {typed} of {len(m.cols)} columns, the others are compared on non-null count only"
        else:
            basis = "from the select list; types unknown, so only non-null counts are compared"
        return [(c, types.get(c, "")) for c in m.cols], basis
    return [], "column list unknown: only the row count is compared"


class SummaryRow(TypedDict):
    """One row of reconciliation/models.csv: a model and what its query pair compares."""
    model: str
    old_table: str  # catalog.schema.table
    columns: int  # number of columns compared
    basis: str  # where the list of columns comes from
    caveats: str


def write(gen: Generator, project_dir: str | Path, out_dir: str | Path) -> list[SummaryRow]:
    """Write the query pairs and return one summary row per model."""
    project_dir, out_dir = Path(project_dir), Path(out_dir)
    (project_dir / "analyses" / "reconciliation").mkdir(parents=True, exist_ok=True)
    (out_dir / "old").mkdir(parents=True, exist_ok=True)
    rows: list[SummaryRow] = []
    for m in gen.models:
        if m.table.startswith("files."):  # the old side is a file, not a table that can be queried
            rows.append({"model": m.name, "old_table": m.table, "columns": 0, "basis": "exported file",
                         "caveats": "no query pair: compare the exported file with the model by hand"})
            continue
        cols, basis = model_columns(m)
        head = safetext.one_line(f"-- Reconciliation for {m.name} against {m.table} (columns {basis}).") + "\n"
        (out_dir / "old" / f"{m.name}.sql").write_text(
            head + "-- Run on the old SQL Server and save the result as old/" + m.name + ".csv.\n" + old_query(m.table, cols), encoding="utf-8")
        caveats = []
        try:
            new_sql = new_query(m.name, cols, gen.dialect)
        except SQL_ERRORS as e:  # one odd column name must not stop the whole assessment
            new_sql = new_query(m.name, [], gen.dialect)
            caveats.append(f"new-side query has the row count only: its column checks could not be written ({type(e).__name__})")
        # dbt renders an analysis like a model: text from the package must not be taken for Jinja
        (project_dir / "analyses" / "reconciliation" / f"reconcile_{m.name}.sql").write_text(
            safetext.literal(head) + "-- `dbt compile`, run the compiled SQL on the new platform and save the result as new/" + m.name + ".csv.\n"
            + safetext.body(new_sql), encoding="utf-8")
        if m.rank == 2:
            caveats.append("model needs manual work: expect differences until its TODOs are resolved")
        if m.gap_cols:
            caveats.append("has generated key columns that will not match old identity values")
        if m.config.get("materialized") == "incremental":
            caveats.append("incremental: compare after a full refresh, or restrict both sides to the same load window")
        rows.append({"model": m.name, "old_table": m.table, "columns": len(cols), "basis": basis, "caveats": "; ".join(caveats)})
    with open(out_dir / "models.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["model", "old_table", "columns", "basis", "caveats"], lineterminator="\n")
        w.writeheader()
        w.writerows({key: safetext.csv_cell(value) for key, value in row.items()} for row in rows)
    (out_dir / "RUNBOOK.md").write_text(runbook(), encoding="utf-8")
    return rows


def runbook() -> str:
    """The cutover runbook shipped with the package (src/modernizer/reconciliation-runbook.md in the repository)."""
    return (Path(__file__).parent / "reconciliation-runbook.md").read_text(encoding="utf-8")


def _norm(value: str | None) -> Decimal | str | None:
    v = (value or "").strip()
    if v.upper() in ("", "NULL", "NONE"):
        return None
    try:
        d = Decimal(v)
    except InvalidOperation:
        return v
    return d if d.is_finite() else v


def read_result(path: str | Path) -> dict[str, str]:
    """{check_name: value} from a CSV with the two result columns (header optional)."""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delimiter = max(",;\t|", key=first.count) if first else ","  # sqlcmd, SSMS and client tools export differently
    out: dict[str, str] = {}
    for row in csv.reader(text.splitlines(), delimiter=delimiter):
        if len(row) >= 2 and row[0].strip().lower() != "check_name":
            out[row[0].strip()] = row[1]
    return out


def diff(old: dict[str, str], new: dict[str, str], tolerance: Decimal = Decimal("0")) -> list[tuple[str, str, str]]:
    """Compare two {check: value} results. Returns [(check, old, new)] for every difference.

    The tolerance applies to sums only. Counts, lengths and dates must be equal.
    """
    out = []
    for check in sorted(set(old) | set(new)):
        a, b = _norm(old.get(check)), _norm(new.get(check))
        if check not in old or check not in new:
            out.append((check, old.get(check, "<missing>"), new.get(check, "<missing>")))
        elif isinstance(a, Decimal) and isinstance(b, Decimal):
            if abs(a - b) > (tolerance if check.endswith(".sum") else 0):
                out.append((check, old[check], new[check]))
        elif a != b:
            out.append((check, old[check], new[check]))
    return out

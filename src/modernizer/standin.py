"""Empty, typed DuckDB stand-ins for the source tables of a generated project.

The source databases of an SSIS estate are rarely at hand when a draft project
is generated. To find out whether the generated SQL is at least valid, this
module creates every source table the project reads, with the columns the
packages mention and no rows, so that `dbt build` can bind and run each model.

It proves that the SQL parses, that every referenced column exists and that
types agree where the package states them. It proves nothing about results.
Column types come from the package metadata; where a package does not state
one, the column is created as varchar.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp

from . import sqlx
from .assess import catalog_of, comp_tables
from .dtsx import Package

if TYPE_CHECKING:
    from .dbtgen import Generator

# The columns of the tables the packages read: 'catalog.schema.table' in lower case -> {column: DuckDB type, or "" when no type is stated}.
SourceColumns = dict[str, dict[str, str]]

DUCKDB_TYPES = {
    "i1": "smallint", "i2": "smallint", "i4": "integer", "i8": "bigint", "ui1": "smallint", "ui2": "integer", "ui4": "bigint", "ui8": "bigint",
    "r4": "real", "r8": "double", "numeric": "decimal(38,6)", "decimal": "decimal(38,6)", "cy": "decimal(19,4)", "bool": "boolean",
    "dbDate": "date", "date": "timestamp", "dbTimeStamp": "timestamp", "dbTimeStamp2": "timestamp", "dbTimeStampOffset": "timestamptz",
    "dbTime": "time", "dbTime2": "time", "guid": "uuid", "bytes": "blob", "image": "blob",
}


def _add(cols: SourceColumns, table: str, name: str, dtype: str = "") -> None:
    """Record a column of a table; a known type wins over an unknown one."""
    if not name or name == "*":
        return
    known = cols.setdefault(table.lower(), {})
    key = next((k for k in known if k.lower() == name.lower()), name)
    if not known.get(key):
        known[key] = DUCKDB_TYPES.get(dtype, "") if dtype else ""


def _from_query(cols: SourceColumns, cat: str, sql: str, typed: dict[str, str] | None = None) -> None:
    """Columns a query reads, per table. typed: {output column name: SSIS type} of the component, if known."""
    typed = {k.lower(): v for k, v in (typed or {}).items()}
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except sqlx.SQL_ERRORS:
        return
    by_table = sqlx.columns_by_table(tree)
    star = any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for s in tree.find_all(exp.Select) for e in s.expressions)
    for table, names in by_table.items():
        for n in names:
            _add(cols, sqlx.table_id(cat, table), n, typed.get(n.lower(), ""))
        if star and len(by_table) == 1:  # select * from one table: the output columns are the table's columns
            for n, dt in typed.items():
                _add(cols, sqlx.table_id(cat, table), n, dt)


def source_columns(packages: list[Package]) -> SourceColumns:
    """{'catalog.schema.table' (lower case): {column: duckdb type or ''}} for everything the packages read."""
    cols: SourceColumns = {}
    for pkg in packages:
        for t in pkg.running_tasks:
            if t.kind == "sql" and t.sql:
                cat = catalog_of(pkg.connections.get(t.connection))
                _from_query(cols, cat, t.sql)
            if not t.dataflow:
                continue
            for c in t.dataflow.components.values():
                cat = catalog_of(pkg.connections.get(c.connection))
                out = {n: dt for o in c.outputs for n, dt, _p in o.columns}
                if c.kind in ("source", "file_source"):
                    if c.query and c.kind == "source":
                        _from_query(cols, cat, c.query, out)
                    else:
                        for tid in comp_tables(pkg, c):
                            for n, dt in out.items():
                                _add(cols, tid, n, dt)
                elif c.kind == "lookup":
                    # reference columns take the type of the column they are joined or copied to
                    ref = {reference: c.in_types.get(name, "") for name, reference in c.lookup.joins}
                    ref.update({reference: out.get(name, "") for name, reference in c.lookup.copies})
                    if c.query:
                        _from_query(cols, cat, c.query, ref)
                    else:
                        for tid in comp_tables(pkg, c):
                            for n, dt in ref.items():
                                _add(cols, tid, n, dt)
    return cols


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def create(gen: Generator, packages: list[Package], folder: str | Path) -> tuple[str, int]:
    """Create the stand-in databases for a generated project and return the dbt profile text.

    One DuckDB file per source catalog, attached under the catalog's name, as in the demo.
    """
    import duckdb

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    cols = source_columns(packages)
    untyped = 0
    by_db: dict[str, list[tuple[str, str, str | None]]] = {}
    for s in gen.sources.values():
        for table in s["tables"]:
            by_db.setdefault(s["database"] or "dev", []).append((s["schema"], table, s["database"]))
    main = folder / "dev.duckdb"
    attach = []
    for db, tables in sorted(by_db.items(), key=lambda kv: kv[0] != "dev"):
        path = main if db == "dev" else folder / (re.sub(r"[^A-Za-z0-9_]", "_", db) + ".duckdb")
        con = duckdb.connect(str(path))
        for schema, table, catalog in tables:
            tid = f"{catalog}.{schema}.{table}" if catalog else f"files.landing.{table}"
            known = cols.get(tid.lower(), {})
            untyped += sum(1 for v in known.values() if not v)
            ddl = ", ".join(f"{_ident(n)} {t or 'varchar'}" for n, t in known.items()) or "todo_no_columns_known varchar"
            con.execute(f"create schema if not exists {_ident(schema)}")
            con.execute(f"create table if not exists {_ident(schema)}.{_ident(table)} ({ddl})")
        con.close()
        if db != "dev":
            attach.append(f"        - {{path: '{path.as_posix()}', alias: {_ident(db)}, read_only: true}}")
    if not main.exists():
        duckdb.connect(str(main)).close()
    profile = ("modernized:\n  target: standin\n  outputs:\n    standin:\n      type: duckdb\n"
               f"      path: '{main.as_posix()}'\n" + ("      attach:\n" + "\n".join(attach) + "\n" if attach else ""))
    return profile, untyped

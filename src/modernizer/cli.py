"""Command line: modernizer assess <ssis folder> --out <dir> [--target fabric]"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from importlib.metadata import version
from pathlib import Path
from typing import Any, NoReturn

import yaml

from . import collineage, crypto, estate, procs, reconcile
from .assess import DEFAULT_EFFORT, assess
from .dbtgen import Generator
from .dtsx import parse_folder
from .report import mermaid, render

TARGETS = ["fabric", "tsql", "snowflake", "databricks", "bigquery", "postgres", "duckdb"]
# Exit codes: 0 done; 1 the answer is "no" (reconcile-diff found differences); 2 the command could not be run as given.


def fail(message: str) -> NoReturn:
    """Stop with a message about what the user gave the command, not with a traceback."""
    print(f"modernizer: {message}", file=sys.stderr)
    raise SystemExit(2)


def existing(path: str | Path, what: str, folder: bool = False) -> Path:
    """The path, or a clean stop when it does not exist. An option that names nothing must not pass for an empty result."""
    path = Path(path)
    if not (path.is_dir() if folder else path.exists()):
        fail(f"{what} {path} does not exist" + (" or is not a folder" if folder else ""))
    return path


def read_yaml(path: str | Path, what: str) -> dict[str, Any]:
    """A YAML file that holds a mapping; a clean stop when it is missing, unreadable or something else."""
    try:
        data = yaml.safe_load(existing(path, what).read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, OSError) as error:
        fail(f"{what} {path} could not be read as YAML: {' '.join(str(error).split())[:200]}")
    if data is not None and not isinstance(data, dict):
        fail(f"{what} {path} must hold a mapping of settings, not a {type(data).__name__}")
    return data or {}


def read_effort(path: str | Path) -> dict[str, Any]:
    """The effort assumptions from a file. An unknown setting is refused: a misspelt one would silently change nothing."""
    effort = read_yaml(path, "effort file")
    unknown = sorted(set(effort) - set(DEFAULT_EFFORT))
    rates = effort.get("hours_per_point") or {}
    if not isinstance(rates, dict):
        fail(f"effort file {path}: hours_per_point must be a mapping of mode to hours")
    unknown += sorted(f"hours_per_point.{mode}" for mode in set(rates) - set(DEFAULT_EFFORT["hours_per_point"]))
    if unknown:
        fail(f"effort file {path} has settings this tool does not know: {', '.join(unknown)}. Known: {', '.join(sorted(DEFAULT_EFFORT))}; "
             f"hours_per_point takes {', '.join(sorted(DEFAULT_EFFORT['hours_per_point']))}")
    return effort


def cmd_assess(a: argparse.Namespace) -> None:
    existing(a.folder, "SSIS folder or package")
    packages = parse_folder(a.folder)
    if not packages:
        fail(f"no .dtsx files under {a.folder}")
    effort = read_effort(a.effort) if a.effort else None
    procedures = procs.load(existing(a.procedures, "procedure folder", folder=True)) if a.procedures else None
    if a.ddl:
        existing(a.ddl, "table definition script or folder")
    if a.keys:
        existing(a.keys, "key folder", folder=True)
    lifetimes = read_yaml(a.data_lifetime, "data lifetime file") if a.data_lifetime else {}
    endpoints = read_yaml(a.endpoints, "endpoints file").get("endpoints", []) if a.endpoints else []
    # A package the tool fails on becomes an item scored as manual work; the others are still assessed.
    packages, failed = estate.isolate(packages, a.target)
    for name, reason in failed:
        print(f"WARNING {name}: {reason}", file=sys.stderr)
    result = assess(packages, effort, procedures)
    if procedures is not None:
        sized = sum(1 for i in result["items"] if i["kind"] in ("proc_dml", "proc_query", "proc_repeat"))
        left = sum(1 for i in result["items"] if i["kind"] in ("sql_exec_proc", "source_proc"))
        print(f"stored procedures: {len(procedures)} read from {a.procedures}; {sized} calls sized from source, {left} calls without source")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    proj = out / "dbt_project"
    # Both folders are written anew, so that no file of an earlier run is left among the new ones.
    for folder in (proj, out / "reconciliation"):
        if folder.exists():
            print(f"replacing {folder}: it is rebuilt on every run, so edit a copy of the draft, not the draft")
            shutil.rmtree(folder, ignore_errors=True)
    table_classes, unread = reconcile.classes_from_ddl(a.ddl) if a.ddl else ({}, 0)
    if a.ddl:
        print(f"table definitions: {len(table_classes)} tables read from {a.ddl}" + (f"; {unread} batch(es) could not be parsed" if unread else ""))
    gen = Generator(packages, result, a.target, table_classes).run()
    gen.write(proj)
    recon = reconcile.write(gen, proj, out / "reconciliation")
    col_rows = collineage.column_lineage(packages)
    collineage.write_csv(col_rows, out / "column_lineage.csv")
    col = collineage.summary(col_rows)
    rows = crypto.inventory(packages, lifetimes, endpoints, a.keys)
    crypto.write_csv(rows, out / "crypto_inventory.csv")
    (out / "lineage.mmd").write_text(mermaid(result["edges"]) + "\n", encoding="utf-8")
    (out / "report.html").write_text(render(result, gen, rows, a.target, a.title), encoding="utf-8")
    dump: dict[str, Any] = {k: result[k] for k in ("totals", "packages", "items", "edges", "waves", "orchestrators", "hotspots", "effort")}
    dump["models"] = [{k: getattr(m, k) for k in ("name", "folder", "package", "task", "table", "rank", "notes")} for m in gen.models]
    dump["crypto"] = rows
    dump["column_lineage"] = {"summary": col, "columns": col_rows}
    (out / "assessment.json").write_text(json.dumps(dump, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
    t = result["totals"]
    print(f"{t['packages']} packages, {t['tasks']} tasks, {t['points']} complexity points")
    print(f"converted: {t['pct_auto']}% automatic, {t['pct_review']}% needs review, {t['pct_manual']}% manual, {t['pct_outside_dbt']}% outside dbt")
    print(f"estimated effort: {t['hours_low']}-{t['hours_high']} hours ({t['days_low']}-{t['days_high']} days); manual baseline {t['manual_baseline_hours']} hours")
    print(f"{len(gen.models)} draft models in {proj}")
    print(f"reconciliation: {len(recon)} query pairs and a runbook in {out / 'reconciliation'}")
    print(f"column lineage: {col['columns']} target columns, {col['traced_to_source_columns']} traced to source columns, "
          f"{col['ends_at_procedure']} end at a stored procedure, {col['needs_verification']} with candidates to verify, "
          f"{col['partly_unresolved'] + col['unresolved']} partly or fully unresolved")
    print(f"crypto inventory: {len(rows)} entries, " + ", ".join(f"{p}: {sum(1 for r in rows if r['priority'] == p)}" for p in ("P0", "P1", "P2", "P2?", "P3") if any(r['priority'] == p for r in rows)))
    print(f"report: {out / 'report.html'}")


def cmd_crypto(a: argparse.Namespace) -> None:
    lifetimes = read_yaml(a.data_lifetime, "data lifetime file") if a.data_lifetime else {}
    endpoints = read_yaml(a.endpoints, "endpoints file").get("endpoints", []) if a.endpoints else []
    packages = parse_folder(existing(a.ssis, "SSIS folder or package")) if a.ssis else []
    if a.keys:
        existing(a.keys, "key folder", folder=True)
    rows = crypto.inventory(packages, lifetimes, endpoints, a.keys)
    crypto.write_csv(rows, a.out)
    for r in rows:
        print(f"{r['priority']:4} {r['asset']:22} {r['exposure']:24} {r['findings'][:90]}")
    print(f"wrote {a.out}")


def cmd_reconcile_diff(a: argparse.Namespace) -> None:
    try:
        tolerance = Decimal(a.tolerance)
    except InvalidOperation:
        fail(f"--tolerance must be a number, got '{a.tolerance}'")
    try:
        old, new = reconcile.read_result(existing(a.old, "result file")), reconcile.read_result(existing(a.new, "result file"))
    except (UnicodeDecodeError, OSError) as error:
        fail(f"a result file could not be read: {error}")
    for side, path, result in (("old", a.old, old), ("new", a.new, new)):
        if "row_count" not in result:  # an empty or unreadable file must not look like a match
            fail(f"{path}: no row_count check found in the {side} result; expected two columns, check_name and check_value")
    diffs = reconcile.diff(old, new, tolerance)
    for check, was, now in diffs:
        print(f"DIFF {check}: old={was} new={now}")
    print(f"{len(diffs)} difference(s)")
    if diffs:
        raise SystemExit(1)


def cmd_reconcile_queries(a: argparse.Namespace) -> None:
    try:
        cols = reconcile.parse_columns(a.columns)
    except ValueError as error:
        fail(f"--columns: {error}")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "old.sql").write_text(reconcile.old_query(a.old_table, cols), encoding="utf-8")
    (out / "new.sql").write_text(reconcile.new_query("", cols, a.target, relation=a.new_table), encoding="utf-8")
    print(f"wrote {out / 'old.sql'} (T-SQL, {a.old_table}) and {out / 'new.sql'} ({a.target}, {a.new_table}); {len(cols)} columns")


def cmd_column_impact(a: argparse.Namespace) -> None:
    rows = collineage.column_lineage(parse_folder(existing(a.folder, "SSIS folder or package")))
    certain, possible = collineage.impact(rows, a.column)
    if not collineage.is_known_column(rows, a.column):
        print(f"{a.column} is not read by any traced column. Check the spelling against column_lineage.csv.")
    print(f"{len(certain)} target column(s) depend on {a.column}:")
    for table, column in certain:
        print(f"  {table}.{column}")
    if possible:
        print(f"{len(possible)} more may depend on it (the package does not say for certain; verify manually):")
        for table, column in possible:
            print(f"  {table}.{column}")
    untraced = sum(r["kind"] in ("unresolved", "partial") for r in rows)
    if untraced:
        print(f"{untraced} target column(s) in these packages are not fully traced and could also depend on it.")


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="modernizer", description="Assess an SSIS estate and draft its dbt replacement.")
    ap.add_argument("--version", action="version", version=f"modernizer {version('etl-modernizer')}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("assess", help="inventory, estimate, lineage, draft dbt project, report")
    s.add_argument("folder")
    s.add_argument("--out", default="out")
    s.add_argument("--target", default="fabric", choices=TARGETS)
    s.add_argument("--effort", help="YAML overriding the effort assumptions")
    s.add_argument("--data-lifetime", help="YAML: how long each connection's data must stay confidential")
    s.add_argument("--endpoints", help="YAML list of TLS endpoints to scan live")
    s.add_argument("--keys", help="folder with certificate (.pem/.crt) and SSH public key (.pub) files")
    s.add_argument("--procedures", help="folder with stored procedure source (.sql): calls are sized from the procedure bodies")
    s.add_argument("--ddl", help="CREATE TABLE scripts (.sql file or folder): column types for the reconciliation checks of models built from SQL")
    s.add_argument("--title", default="SSIS migration assessment")
    s.set_defaults(func=cmd_assess)
    c = sub.add_parser("crypto", help="crypto dependency inventory only")
    c.add_argument("--ssis")
    c.add_argument("--data-lifetime")
    c.add_argument("--endpoints")
    c.add_argument("--keys")
    c.add_argument("--out", default="crypto_inventory.csv")
    c.set_defaults(func=cmd_crypto)
    q = sub.add_parser("reconcile-queries", help="write a reconciliation query pair for any old table and new table; no SSIS package needed")
    q.add_argument("--old-table", required=True, help="old SQL Server table, for example DWH.dw.FactSales")
    q.add_argument("--new-table", required=True, help="new table or view as it is written on the target, for example analytics.fct_sales")
    q.add_argument("--columns", required=True, help='columns to compare with their class: "OrderID:numeric, Customer Name:text, OrderDate:date, Notes"')
    q.add_argument("--target", default="fabric", choices=TARGETS)
    q.add_argument("--out", default="reconciliation")
    q.set_defaults(func=cmd_reconcile_queries)
    i = sub.add_parser("column-impact", help="list the target columns that are made from a source column")
    i.add_argument("folder")
    i.add_argument("column", help="catalog.schema.table.column, as written in column_lineage.csv")
    i.set_defaults(func=cmd_column_impact)
    d = sub.add_parser("reconcile-diff", help="compare the saved results of an old-side and a new-side reconciliation query")
    d.add_argument("old", help="CSV with check_name, check_value from the old table")
    d.add_argument("new", help="CSV with check_name, check_value from the new model")
    d.add_argument("--tolerance", default="0", help="allowed absolute difference for numeric checks")
    d.set_defaults(func=cmd_reconcile_diff)
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # a name the console cannot show is written with escapes, not as an error
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    a.func(a)


if __name__ == "__main__":
    main()

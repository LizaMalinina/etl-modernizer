"""Command line: modernizer assess <ssis folder> --out <dir> [--target fabric]"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import yaml

from . import collineage, crypto, procs, reconcile
from .assess import assess, mermaid
from .dbtgen import Generator
from .dtsx import parse_folder
from .report import render

TARGETS = ["fabric", "tsql", "snowflake", "databricks", "bigquery", "postgres", "duckdb"]


def cmd_assess(a):
    packages = parse_folder(a.folder)
    if not packages:
        raise SystemExit(f"no .dtsx files under {a.folder}")
    effort = yaml.safe_load(Path(a.effort).read_text(encoding="utf-8")) if a.effort else None
    procedures = procs.load(a.procedures) if a.procedures else None
    result = assess(packages, effort, procedures)
    if procedures is not None:
        sized = sum(1 for i in result["items"] if i["kind"] in ("proc_dml", "proc_query", "proc_repeat"))
        left = sum(1 for i in result["items"] if i["kind"] in ("sql_exec_proc", "source_proc"))
        print(f"stored procedures: {len(procedures)} read from {a.procedures}; {sized} calls sized from source, {left} calls without source")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    proj = out / "dbt_project"
    shutil.rmtree(proj, ignore_errors=True)
    table_classes, unread = reconcile.classes_from_ddl(a.ddl) if a.ddl else ({}, 0)
    if a.ddl:
        print(f"table definitions: {len(table_classes)} tables read from {a.ddl}" + (f"; {unread} batch(es) could not be parsed" if unread else ""))
    gen = Generator(packages, result, a.target, table_classes).run()
    gen.write(proj)
    recon = reconcile.write(gen, proj, out / "reconciliation")
    col_rows = collineage.column_lineage(packages)
    collineage.write_csv(col_rows, out / "column_lineage.csv")
    col = collineage.summary(col_rows)
    lifetimes = yaml.safe_load(Path(a.data_lifetime).read_text(encoding="utf-8")) if a.data_lifetime else {}
    endpoints = (yaml.safe_load(Path(a.endpoints).read_text(encoding="utf-8")) or {}).get("endpoints", []) if a.endpoints else []
    rows = crypto.inventory(packages, lifetimes, endpoints, a.keys)
    crypto.write_csv(rows, out / "crypto_inventory.csv")
    (out / "lineage.mmd").write_text(mermaid(result["edges"]) + "\n", encoding="utf-8")
    (out / "report.html").write_text(render(result, gen, rows, a.target, a.title), encoding="utf-8")
    dump = {k: result[k] for k in ("totals", "packages", "items", "edges", "waves", "orchestrators", "hotspots", "effort")}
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


def cmd_crypto(a):
    lifetimes = yaml.safe_load(Path(a.data_lifetime).read_text(encoding="utf-8")) if a.data_lifetime else {}
    endpoints = (yaml.safe_load(Path(a.endpoints).read_text(encoding="utf-8")) or {}).get("endpoints", []) if a.endpoints else []
    packages = parse_folder(a.ssis) if a.ssis else []
    rows = crypto.inventory(packages, lifetimes, endpoints, a.keys)
    crypto.write_csv(rows, a.out)
    for r in rows:
        print(f"{r['priority']:4} {r['asset']:22} {r['exposure']:24} {r['findings'][:90]}")
    print(f"wrote {a.out}")


def cmd_reconcile_diff(a):
    from decimal import Decimal
    try:
        tolerance = Decimal(a.tolerance)
    except Exception:
        raise SystemExit(f"--tolerance must be a number, got '{a.tolerance}'")
    old, new = reconcile.read_result(a.old), reconcile.read_result(a.new)
    for side, path, result in (("old", a.old, old), ("new", a.new, new)):
        if "row_count" not in result:  # an empty or unreadable file must not look like a match
            raise SystemExit(f"{path}: no row_count check found in the {side} result; expected two columns, check_name and check_value")
    diffs = reconcile.diff(old, new, tolerance)
    for check, old, new in diffs:
        print(f"DIFF {check}: old={old} new={new}")
    print(f"{len(diffs)} difference(s)")
    if diffs:
        raise SystemExit(1)


def cmd_reconcile_queries(a):
    cols = reconcile.parse_columns(a.columns)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "old.sql").write_text(reconcile.old_query(a.old_table, cols), encoding="utf-8")
    (out / "new.sql").write_text(reconcile.new_query("", cols, a.target, relation=a.new_table), encoding="utf-8")
    print(f"wrote {out / 'old.sql'} (T-SQL, {a.old_table}) and {out / 'new.sql'} ({a.target}, {a.new_table}); {len(cols)} columns")


def cmd_column_impact(a):
    if not Path(a.folder).exists():
        sys.exit(f"{a.folder} does not exist")
    rows = collineage.column_lineage(parse_folder(a.folder))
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


def main(argv=None):
    ap = argparse.ArgumentParser(prog="modernizer", description="Assess an SSIS estate and draft its dbt replacement.")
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
    a.func(a)


if __name__ == "__main__":
    main()

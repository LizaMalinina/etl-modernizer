"""Column-level lineage from the lineage ids in SSIS packages.

SSIS identifies every pipeline column by the id of the output column that
produced it, and every input column carries that id. A destination column can
therefore be followed back, step by step, to the columns it is made from:

  destination input column -> producing output column -> that component's own
  inputs (derived column expressions, conversions, lookups, unions, merge
  joins, sorts, aggregates) -> ... -> source component columns -> table columns

Nothing is inferred from column names. Where a step cannot be followed (a
script component, a custom component, a query that cannot be opened), the
column is reported as partly or fully unresolved, with the component named.
"""
from __future__ import annotations

import csv
import re
from collections import Counter

import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage

from . import sqlx
from .assess import catalog_of, comp_tables, dest_table, upstream_components

REF = re.compile(r"#\{([^}]+)\}")
# output column property that names the input column or lineage id it is made from
LINK_PROPS = ("SourceInputColumnLineageID", "InputColumnID", "SortColumnId", "AggregationColumnId", "CustomLineageID")
OPAQUE = {"script_component": "script component", "custom_component": "custom component", "oledb_command": "OLE DB command",
          "data_mining_query": "data mining query", "term_extraction": "term extraction", "term_lookup": "term lookup",
          "fuzzy_lookup": "fuzzy lookup", "unknown": "unrecognised component"}


def query_column_sources(sql, column, catalog):
    """Base table columns a query result column is made from: ([catalog.schema.table.column], note)."""
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:
        return [], "query could not be parsed"
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    tables = sorted({f"{t.db or 'dbo'}.{t.name}" for t in tree.find_all(exp.Table) if t.name and t.name.lower() not in ctes})
    # the tracer lower-cases names; give them back the spelling used in the query
    spelling = {t.name.lower(): t.name for t in tree.find_all(exp.Table)}
    spelling.update({t.db.lower(): t.db for t in tree.find_all(exp.Table) if t.db})
    spelling.update({c.name.lower(): c.name for c in tree.find_all(exp.Column)})
    as_written = lambda name: spelling.get(name.lower(), name)
    try:
        root = lineage(column, tree, schema=None, dialect="tsql")
        found = sorted({f"{catalog}.{as_written(s.source.db) if s.source.db else 'dbo'}.{as_written(s.source.name)}.{as_written(s.name.split('.')[-1])}"
                        for s in root.walk() if isinstance(s.source, exp.Table) and s.name.split(".")[-1] != "*"})
        if found:
            return found, ""
    except Exception:
        pass
    # select * (or an unqualified column) from exactly one table: the column can only be that table's
    if len(tables) == 1:
        return [f"{catalog}.{tables[0]}.{column}"], ""
    return [], "query column could not be tied to one table"


class FlowTracer:
    """Traces the columns of one data flow."""

    def __init__(self, pkg, task):
        self.pkg, self.task, self.df = pkg, task, task.dataflow
        self.visited = set()  # lineage ids touched while tracing the current destination column
        self.producer = {}  # lineage id -> (component, output name, column name, external name)
        self.input_lineage = {}  # input column refId -> lineage id
        for c in self.df.components.values():
            for lid, (out, name, external) in c.out_ids.items():
                self.producer[lid] = (c, out, name, external)
            for ref, _name, lid, _props in c.in_lineage:
                self.input_lineage[ref] = lid

    def trace(self, lid, seen=frozenset()):
        """(sources, via, notes) for a pipeline column. Sources are strings; an unresolved branch adds a note."""
        if lid in seen:
            return set(), [], []
        seen = seen | {lid}
        self.visited.add(lid)
        hit = self.producer.get(lid)
        if hit is None:
            return set(), [], [f"column id not found in the data flow: {lid[-60:]}"]
        comp, _out, name, external = hit
        column = next((p for n, _dt, p in [(n, dt, p) for o in comp.outputs for n, dt, p in o.columns] if n == name), {})
        cat = catalog_of(self.pkg.connections.get(comp.connection))

        if comp.kind in ("source", "file_source"):
            return self._from_source(comp, name, external or name, cat)
        if comp.kind in OPAQUE and not any(column.get(p) for p in LINK_PROPS):
            return set(), [comp.name], [f"computed by {OPAQUE[comp.kind]} '{comp.name}'"]
        if comp.kind == "lookup" and column.get("CopyFromReferenceColumn"):
            return self._from_lookup(comp, column["CopyFromReferenceColumn"], cat)
        if comp.kind == "derived":
            raw = column.get("Expression") or ""
            refs = REF.findall(raw)
            if not refs and column.get("FriendlyExpression"):  # no ids in the expression: use the names of its inputs
                friendly = column["FriendlyExpression"]
                refs = [l for _r, n, l, _p in comp.in_lineage if re.search(rf"(?<![\w\]]){re.escape(n)}(?![\w\[])|\[{re.escape(n)}\]", friendly)]
            return self._combine(refs, [comp.name], seen, empty_note="" if raw or column.get("FriendlyExpression") else "derived column without an expression")
        if comp.kind == "union":
            refs = [l for _r, _n, l, p in comp.in_lineage if p.get("OutputColumnLineageID", "").strip("#{}") == lid]
            return self._combine(refs, [], seen, empty_note=f"union '{comp.name}' maps no input to this column")
        links = [column[p].strip("#{}") for p in LINK_PROPS if column.get(p)]
        if links:  # conversion, merge join, sort, aggregate: the property names the input column
            refs = [self.input_lineage.get(x, x) for x in links]
            via = [comp.name] if comp.kind in ("convert", "aggregate") else []
            return self._combine(refs, via, seen)
        if comp.kind == "aggregate":  # count(*) has no input column
            return set(), [comp.name], []
        return set(), [comp.name], [f"'{comp.name}' ({comp.kind.replace('_', ' ')}) does not say what this column is made from"]

    def _combine(self, refs, via, seen, empty_note=""):
        sources, notes = set(), []
        for ref in refs:
            s, v, n = self.trace(ref, seen)
            sources |= s
            via = via + [x for x in v if x not in via]
            notes += [x for x in n if x not in notes]
        if not refs and empty_note:
            notes.append(empty_note)
        return sources, via, notes

    def _from_source(self, comp, name, external, cat):
        if comp.kind == "file_source":
            return {f"{comp_tables(self.pkg, comp)[0]}.{external}"}, [], []
        command = comp.props.get("SqlCommand")
        if not command:
            tables = comp_tables(self.pkg, comp)
            return ({f"{tables[0]}.{external}"}, [], []) if tables else (set(), [], [f"source '{comp.name}' names no table" + (f": {comp.dynamic}" if comp.dynamic else "")])
        kind = sqlx.source_kind(command)
        if kind == "proc":
            from .procs import called_procedure
            return {f"procedure {called_procedure(command) or '?'}.{external}"}, [], []
        found, note = query_column_sources(command, external, cat)
        return (set(found), [], []) if found else (set(), [], [f"source '{comp.name}': {note}"])

    def _from_lookup(self, comp, ref_column, cat):
        if str(comp.props.get("ConnectionType", "0")) == "1":
            return set(), [comp.name], [f"lookup '{comp.name}' reads a cache connection"]
        command = comp.props.get("SqlCommand")
        if command:
            found, note = query_column_sources(command, ref_column, cat)
            return (set(found), [comp.name], []) if found else (set(), [comp.name], [f"lookup '{comp.name}': {note}"])
        tables = comp_tables(self.pkg, comp)
        return ({f"{tables[0]}.{ref_column}"}, [comp.name], []) if tables else (set(), [comp.name], [f"lookup '{comp.name}' names no reference table"])

    def destination_columns(self, dest):
        """One row per mapped column of a destination component."""
        target = dest_table(self.pkg, dest) if dest.kind == "destination" else f"files.export.{sqlx.snake(dest.connection or dest.name)}"
        upstream = [self.df.components[r] for r in upstream_components(self.df, dest.ref)]
        mapped = {p: e for p, e, _dt in dest.col_map}
        rows = []
        if not dest.in_lineage:  # the package records no column mapping for this destination: say so, do not skip it
            return [{"package": self.pkg.name, "task": self.task.name, "target_table": target or "", "target_column": "*", "kind": "unresolved",
                     "sources": [], "via": [], "note": f"destination '{dest.name}' records no column mapping"}]
        for _ref, name, lid, _props in dest.in_lineage:
            self.visited = set()
            sources, via, notes = self.trace(lid)
            # A derived column can replace a column in place: the id stays, the value changes. Any such
            # replacement of a column on this chain, upstream of the destination, is part of its lineage.
            chain = set(self.visited)
            for c in upstream:
                for _r, n, l, p in c.in_lineage:
                    if c.kind == "derived" and l in chain and (p.get("Expression") or p.get("FriendlyExpression")):
                        s, v, nn = self._combine(REF.findall(p.get("Expression") or ""), [c.name], frozenset())
                        sources |= s
                        via += [x for x in v if x not in via]
                        notes += [x for x in nn if x not in notes]
            target_column = mapped.get(name, name)
            real = sorted(s for s in sources if not s.startswith("procedure "))
            if notes and not sources:
                kind = "unresolved"
            elif notes:
                kind = "partial"
            elif not sources:
                kind = "constant"
            elif not real:
                kind = "procedure"  # ends at the result of a stored procedure, which the package does not open
            elif via or len(sources) > 1:
                kind = "derived"
            else:
                kind = "copied" if real[0].rsplit(".", 1)[-1].lower() == target_column.lower() else "renamed"
            rows.append({"package": self.pkg.name, "task": self.task.name, "target_table": target or "", "target_column": target_column, "kind": kind,
                         "sources": sorted(sources), "via": via, "note": "; ".join(notes)})
        return rows


def column_lineage(packages):
    """One row per destination column of every data flow, and per output column of INSERT ... SELECT and MERGE statements."""
    rows = []
    for pkg in packages:
        for task in pkg.tasks:
            if task.dataflow:
                tracer = FlowTracer(pkg, task)
                for comp in task.dataflow.components.values():
                    if comp.kind in ("destination", "file_destination"):
                        rows += tracer.destination_columns(comp)
            elif task.kind == "sql" and task.sql:
                cat = catalog_of(pkg.connections.get(task.connection))
                for kind, target, _srcs, ast, _raw in sqlx.classify(task.sql):
                    if kind == "merge" and target:  # the USING and WHEN clauses are not followed: say so
                        rows.append({"package": pkg.name, "task": task.name, "target_table": f"{cat}.{target}", "target_column": "*", "kind": "unresolved",
                                     "sources": [], "via": [], "note": "columns of a MERGE statement are not traced"})
                    if kind != "insert_select" or not target or ast is None:
                        continue
                    select = ast.expression.copy()
                    names = [c.name for c in ast.this.expressions] if isinstance(ast.this, exp.Schema) else (sqlx.select_columns(select) or [])
                    first = select if isinstance(select, exp.Select) else select.find(exp.Select)
                    if first is None or len(first.expressions) != len(names):
                        rows.append({"package": pkg.name, "task": task.name, "target_table": f"{cat}.{target}", "target_column": "*", "kind": "unresolved",
                                     "sources": [], "via": [], "note": "select list does not line up with the insert column list"})
                        continue
                    plain_columns = [isinstance(e.unalias(), exp.Column) for e in first.expressions]
                    # name every expression after the column it is inserted into, so that it can be traced by name
                    first.set("expressions", [exp.alias_(e.unalias(), n) for e, n in zip(first.expressions, names)])
                    for i, name in enumerate(names):
                        found, note = query_column_sources(select.sql("tsql"), name, cat)
                        plain = plain_columns[i]
                        row_kind = "unresolved" if not found else ("derived" if len(found) > 1 or not plain else ("copied" if found[0].rsplit(".", 1)[-1].lower() == name.lower() else "renamed"))
                        rows.append({"package": pkg.name, "task": task.name, "target_table": f"{cat}.{target}", "target_column": name, "kind": row_kind,
                                     "sources": found, "via": [], "note": note})
    return rows


def summary(rows):
    kinds = Counter(r["kind"] for r in rows)
    traced = sum(kinds[k] for k in ("copied", "renamed", "derived", "constant"))
    return {"columns": len(rows), "traced_to_source_columns": traced, "ends_at_procedure": kinds["procedure"],
            "partly_unresolved": kinds["partial"], "unresolved": kinds["unresolved"]}


def impact(rows, source_column):
    """Target columns that depend on a source column (catalog.schema.table.column, case-insensitive)."""
    wanted = source_column.lower()
    return sorted({(r["target_table"], r["target_column"]) for r in rows if any(s.lower() == wanted for s in r["sources"])})


def write_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["package", "task", "target_table", "target_column", "kind", "sources", "via", "note"])
        for r in rows:
            w.writerow([r["package"], r["task"], r["target_table"], r["target_column"], r["kind"], "; ".join(r["sources"]), "; ".join(r["via"]), r["note"]])

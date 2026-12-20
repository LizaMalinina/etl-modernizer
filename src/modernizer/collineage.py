"""Column-level lineage from the lineage ids in SSIS packages.

SSIS identifies every pipeline column by the id of the output column that
produced it, and every input column carries that id. A destination column can
therefore be followed back, step by step, to the columns it is made from:

  destination input column -> producing output column -> that component's own
  inputs (derived column expressions, conversions, lookups, unions, merge
  joins, sorts, aggregates) -> ... -> source component columns -> table columns

Three levels of knowledge are kept apart and never mixed:

  sources    columns the value is certainly made from, as the package states
  possible   columns it may be made from: the package narrows the answer to a
             set but does not say which. These need manual verification.
  notes      where nothing can be said, and why

Examples of "possible": a query column that is not qualified with a table
(it comes from one of the tables in the query), and a column computed by a
script or custom component (it is made from some of the columns that component
reads). Nothing is inferred from column names, and the same packages always
give the same result: every list is sorted and no step depends on run time.
"""
from __future__ import annotations

import csv
import re
from collections import Counter
from dataclasses import dataclass, field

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
VERIFY = "verify manually"


@dataclass
class Trace:
    """What is known about one pipeline column."""
    sources: set = field(default_factory=set)
    possible: set = field(default_factory=set)
    via: list = field(default_factory=list)
    hints: list = field(default_factory=list)  # why something is only possible
    notes: list = field(default_factory=list)  # why something is unknown

    def add(self, other):
        self.sources |= other.sources
        self.possible |= other.possible
        for name, items in (("via", other.via), ("hints", other.hints), ("notes", other.notes)):
            mine = getattr(self, name)
            mine += [x for x in items if x not in mine]
        return self

    def demoted(self, hint):
        """The same columns, but only as candidates: something in between may not use all of them."""
        return Trace(set(), self.sources | self.possible, list(self.via), [hint] + [h for h in self.hints if h != hint], list(self.notes))


def _unescape(text):
    """SSIS writes '[' as _x005B_ in some properties."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), text or "")


def query_column_sources(sql, column, catalog):
    """What a query result column is made from: (certain columns, possible columns, note).

    Certain when the query itself ties the column to tables. When the column is
    not qualified and the query reads several tables, it comes from one of them:
    those are returned as possible, never as certain.
    """
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:
        return [], [], "query could not be parsed"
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
            return found, [], ""
    except Exception:
        pass
    # select * (or an unqualified column) from exactly one table: the column can only be that table's
    if len(tables) == 1:
        return [f"{catalog}.{tables[0]}.{column}"], [], ""
    if tables:
        return [], [f"{catalog}.{t}.{column}" for t in tables], f"the query does not say which of its {len(tables)} tables column {column} comes from; {VERIFY}"
    return [], [], "query column could not be tied to a table"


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
        if lid in seen:
            return Trace()
        seen = seen | {lid}
        self.visited.add(lid)
        hit = self.producer.get(lid)
        if hit is None:
            return Trace(notes=[f"column id not found in the data flow: {lid[-60:]}"])
        comp, _out, name, external = hit
        column = next((p for o in comp.outputs for n, _dt, p in o.columns if n == name), {})
        cat = catalog_of(self.pkg.connections.get(comp.connection))

        if comp.kind in ("source", "file_source"):
            return self._from_source(comp, external or name, cat)
        if comp.kind in ("lookup", "fuzzy_lookup") and column.get("CopyFromReferenceColumn"):
            return self._from_lookup(comp, column["CopyFromReferenceColumn"], cat)
        if comp.kind in OPAQUE and not any(column.get(p) for p in LINK_PROPS):
            # The component computes this column in code the package does not expose. It can only use
            # the columns it reads, so those are the candidates.
            inputs = [l for _r, _n, l, _p in comp.in_lineage]
            if not inputs:
                return Trace(via=[comp.name], notes=[f"computed by {OPAQUE[comp.kind]} '{comp.name}', which reads no input columns"])
            return self._combine(inputs, [comp.name], seen).demoted(
                f"computed by {OPAQUE[comp.kind]} '{comp.name}' from some of the columns it reads; {VERIFY}")
        if comp.kind == "derived":
            raw = column.get("Expression") or ""
            refs = REF.findall(raw)
            if not refs and column.get("FriendlyExpression"):  # no ids in the expression: use the names of its inputs
                friendly = column["FriendlyExpression"]
                refs = [l for _r, n, l, _p in comp.in_lineage if re.search(rf"(?<![\w\]]){re.escape(n)}(?![\w\[])|\[{re.escape(n)}\]", friendly)]
            out = self._combine(refs, [comp.name], seen)
            if not raw and not column.get("FriendlyExpression"):
                out.notes.append(f"derived column '{name}' in '{comp.name}' has no expression")
            return out
        if comp.kind == "union":
            refs = [l for _r, _n, l, p in comp.in_lineage if p.get("OutputColumnLineageID", "").strip("#{}") == lid]
            out = self._combine(refs, [], seen)
            if not refs:
                out.notes.append(f"union '{comp.name}' maps no input to this column")
            return out
        links = [column[p].strip("#{}") for p in LINK_PROPS if column.get(p)]
        if links:  # conversion, merge join, sort, aggregate: the property names the input column
            refs = [self.input_lineage.get(x, x) for x in links]
            return self._combine(refs, [comp.name] if comp.kind in ("convert", "aggregate") else [], seen)
        if comp.kind == "aggregate":  # count(*) has no input column
            return Trace(via=[comp.name])
        return Trace(via=[comp.name], notes=[f"'{comp.name}' ({comp.kind.replace('_', ' ')}) does not say what this column is made from"])

    def _combine(self, refs, via, seen):
        out = Trace(via=list(via))
        for ref in refs:
            out.add(self.trace(ref, seen))
        return out

    def _from_query(self, command, column, cat, what):
        found, possible, note = query_column_sources(command, column, cat)
        if found:
            return Trace(sources=set(found))
        if possible:
            return Trace(possible=set(possible), hints=[f"{what}: {note}"])
        return Trace(notes=[f"{what}: {note}"])

    def _from_source(self, comp, external, cat):
        if comp.kind == "file_source":
            return Trace(sources={f"{comp_tables(self.pkg, comp)[0]}.{external}"})
        command = comp.props.get("SqlCommand")
        if not command:
            tables = comp_tables(self.pkg, comp)
            if tables:
                return Trace(sources={f"{tables[0]}.{external}"})
            return Trace(notes=[f"source '{comp.name}' names no table" + (f": {comp.dynamic}" if comp.dynamic else "")])
        if sqlx.source_kind(command) == "proc":
            from .procs import called_procedure
            return Trace(sources={f"procedure {called_procedure(command) or '?'}.{external}"})
        return self._from_query(command, external, cat, f"source '{comp.name}'")

    def _from_lookup(self, comp, ref_column, cat):
        if comp.kind == "fuzzy_lookup":
            table = _unescape(comp.props.get("ReferenceTableName"))
            if table:
                return Trace(sources={f"{cat}.{sqlx.norm_table(table)}.{ref_column}"}, via=[comp.name])
            return Trace(via=[comp.name], notes=[f"fuzzy lookup '{comp.name}' names no reference table"])
        if str(comp.props.get("ConnectionType", "0")) == "1":
            return self._from_cache(comp, ref_column)
        command = comp.props.get("SqlCommand")
        if command:
            out = self._from_query(command, ref_column, cat, f"lookup '{comp.name}'")
            out.via.insert(0, comp.name)
            return out
        tables = comp_tables(self.pkg, comp)
        if tables:
            return Trace(sources={f"{tables[0]}.{ref_column}"}, via=[comp.name])
        return Trace(via=[comp.name], notes=[f"lookup '{comp.name}' names no reference table"])

    def _from_cache(self, comp, ref_column):
        """A lookup on a cache connection reads what a Cache Transform on the same connection wrote."""
        fills = []
        for task in self.pkg.tasks:
            for c in (task.dataflow.components.values() if task.dataflow else []):
                if c.kind == "cache_transform" and c.connection == comp.connection:
                    for _r, name, lid, props in c.in_lineage:
                        if (props.get("CacheColumnName") or name) == ref_column:
                            fills.append((task, c, lid))
        if not fills:
            return Trace(via=[comp.name], notes=[f"lookup '{comp.name}' reads cache connection '{comp.connection}', which nothing in this package fills"])
        out = Trace(via=[comp.name])
        for task, cache, lid in fills:
            tracer = self if task is self.task else FlowTracer(self.pkg, task)
            found = tracer.trace(lid)
            found.via.insert(0, cache.name)
            out.add(found)
        if len(fills) > 1:  # several transforms fill the cache: which one ran last is not in the package
            return out.demoted(f"cache connection '{comp.connection}' is filled in {len(fills)} places; {VERIFY}")
        return out

    def destination_columns(self, dest):
        """One row per mapped column of a destination component."""
        target = dest_table(self.pkg, dest) if dest.kind == "destination" else f"files.export.{sqlx.snake(dest.connection or dest.name)}"
        upstream = [self.df.components[r] for r in upstream_components(self.df, dest.ref)]
        mapped = {p: e for p, e, _dt in dest.col_map}
        if not dest.in_lineage:  # the package records no column mapping for this destination: say so, do not skip it
            return [_row(self.pkg.name, self.task.name, target, "*", Trace(notes=[f"destination '{dest.name}' records no column mapping"]))]
        rows = []
        for _ref, name, lid, _props in dest.in_lineage:
            self.visited = set()
            found = self.trace(lid)
            # A derived column can replace a column in place: the id stays, the value changes. Any such
            # replacement of a column on this chain, upstream of the destination, is part of its lineage.
            chain = set(self.visited)
            for c in upstream:
                for _r, _n, l, p in c.in_lineage:
                    if c.kind == "derived" and l in chain and (p.get("Expression") or p.get("FriendlyExpression")):
                        found.add(self._combine(REF.findall(p.get("Expression") or ""), [c.name], frozenset()))
            rows.append(_row(self.pkg.name, self.task.name, target, mapped.get(name, name), found))
        return rows


def _row(package, task, target, column, found, plain=True):
    """A result row. The kind states how much is known; it never claims more than the trace holds."""
    real = sorted(s for s in found.sources if not s.startswith("procedure "))
    if found.possible:
        kind = "uncertain"  # at least part of the answer is a set of candidates
    elif found.notes and not found.sources:
        kind = "unresolved"
    elif found.notes:
        kind = "partial"
    elif not found.sources:
        kind = "constant"
    elif not real:
        kind = "procedure"  # ends at the result of a stored procedure, which the package does not open
    elif found.via or len(found.sources) > 1 or not plain:
        kind = "derived"
    else:
        kind = "copied" if real[0].rsplit(".", 1)[-1].lower() == column.lower() else "renamed"
    return {"package": package, "task": task, "target_table": target or "", "target_column": column, "kind": kind,
            "sources": sorted(found.sources), "possible_sources": sorted(found.possible - found.sources), "via": list(found.via),
            "note": "; ".join(found.hints + found.notes)}


def _statement_rows(pkg, task, cat, kind, target, ast):
    """Rows for the target columns of one INSERT ... SELECT or MERGE statement."""
    table = f"{cat}.{target}"
    whole = lambda note: [_row(pkg.name, task.name, table, "*", Trace(notes=[note]))]
    if kind == "insert_select":
        select = ast.expression.copy()
        names = [c.name for c in ast.this.expressions] if isinstance(ast.this, exp.Schema) else (sqlx.select_columns(select) or [])
        first = select if isinstance(select, exp.Select) else select.find(exp.Select)
        if first is None or not names or len(first.expressions) != len(names):
            return whole("select list does not line up with the insert column list")
        plain = [isinstance(e.unalias(), exp.Column) for e in first.expressions]
        # name every expression after the column it is inserted into, so that it can be traced by name
        first.set("expressions", [exp.alias_(e.unalias(), n) for e, n in zip(first.expressions, names)])
        rows = []
        for i, name in enumerate(names):
            found, possible, note = query_column_sources(select.sql("tsql"), name, cat)
            trace = Trace(sources=set(found), possible=set(possible), hints=[note] if possible else [], notes=[note] if note and not found and not possible else [])
            constant = not found and not possible and first.expressions[i].find(exp.Column) is None
            rows.append(_row(pkg.name, task.name, table, name, Trace() if constant else trace, plain=plain[i]))
        return rows

    # MERGE: each target column is set by the UPDATE and INSERT branches from columns of the USING source
    using = ast.args.get("using")
    whens = ast.args.get("whens")
    if using is None or whens is None:
        return whole("MERGE statement without a USING source or WHEN branches")
    alias = (using.alias or using.name or "").lower()
    target_alias = (ast.this.alias or ast.this.name or "").lower()
    assigned = {}  # target column -> [expression]
    for when in whens.expressions:
        then = when.args.get("then")
        if isinstance(then, exp.Update):
            for eq in then.expressions:
                if isinstance(eq, exp.EQ):
                    assigned.setdefault(eq.this.name, []).append(eq.expression)
        elif isinstance(then, exp.Insert) and then.this is not None and then.expression is not None:
            cols, values = then.this.expressions, then.expression.expressions
            if len(cols) == len(values):
                for c, v in zip(cols, values):
                    assigned.setdefault(c.name, []).append(v)
    if not assigned:
        return whole("MERGE statement sets no columns that could be read")
    rows = []
    for name in sorted(assigned):
        trace, plain = Trace(), True
        for expression in assigned[name]:
            plain = plain and isinstance(expression, exp.Column)
            for col in expression.find_all(exp.Column):
                qualifier = (col.table or "").lower()
                if qualifier == target_alias and qualifier != alias:
                    continue  # the target's own previous value
                if isinstance(using, exp.Subquery):
                    found, possible, note = query_column_sources(using.this.sql("tsql"), col.name, cat)
                    trace.add(Trace(sources=set(found), possible=set(possible), hints=[note] if possible else [], notes=[note] if note and not found and not possible else []))
                elif isinstance(using, exp.Table):
                    trace.add(Trace(sources={f"{cat}.{using.db or 'dbo'}.{using.name}.{col.name}"}))
                else:
                    trace.notes.append("MERGE source is neither a table nor a query")
        rows.append(_row(pkg.name, task.name, table, name, trace, plain=plain and len(assigned[name]) == 1))
    return rows


def column_lineage(packages):
    """One row per destination column of every data flow, and per target column of INSERT ... SELECT and MERGE statements."""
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
                    if kind in ("insert_select", "merge") and target and ast is not None:
                        rows += _statement_rows(pkg, task, cat, kind, target, ast)
    return rows


def summary(rows):
    kinds = Counter(r["kind"] for r in rows)
    return {"columns": len(rows),
            "traced_to_source_columns": sum(kinds[k] for k in ("copied", "renamed", "derived", "constant")),
            "ends_at_procedure": kinds["procedure"],
            "needs_verification": kinds["uncertain"],
            "partly_unresolved": kinds["partial"],
            "unresolved": kinds["unresolved"]}


def impact(rows, source_column):
    """Target columns made from a source column: (certainly, possibly). Names are compared without case."""
    wanted = source_column.lower()
    certain = sorted({(r["target_table"], r["target_column"]) for r in rows if any(s.lower() == wanted for s in r["sources"])})
    possible = sorted({(r["target_table"], r["target_column"]) for r in rows if any(s.lower() == wanted for s in r["possible_sources"])} - set(certain))
    return certain, possible


def write_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["package", "task", "target_table", "target_column", "kind", "sources", "possible_sources", "via", "note"])
        for r in rows:
            w.writerow([r["package"], r["task"], r["target_table"], r["target_column"], r["kind"], "; ".join(r["sources"]),
                        "; ".join(r["possible_sources"]), "; ".join(r["via"]), r["note"]])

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
reads). A value made from no column is reported with its text: a literal as a
constant, anything else (a variable, a function, a row count) as generated.
Nothing is guessed, and the same packages always give the same result: every
list is sorted and no step depends on run time.
"""
from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast

import sqlglot
from sqlglot import exp
from sqlglot.lineage import Node, lineage

from . import safetext, sqlx
from .assess import catalog_of, comp_tables, dest_table, upstream_components
from .dtsx import ColumnFacts, Component, DataFlow, Package, Task

REF = re.compile(r"#\{([^}]+)\}")
OPAQUE = {"script_component": "script component", "custom_component": "custom component", "oledb_command": "OLE DB command",
          "data_mining_query": "data mining query", "term_extraction": "term extraction", "term_lookup": "term lookup",
          "fuzzy_lookup": "fuzzy lookup", "unknown": "unrecognised component"}
VERIFY = "verify manually"
ROUTINES = ("procedure ", "function ")  # a source that is the result of a routine the package does not open
# an SSIS literal, optionally cast: 1, -2.5, "text", TRUE, NULL(DT_WSTR,50), (DT_STR,10,1252)"text"
SSIS_LITERAL = re.compile(r'^\s*(?:\(\s*DT_\w+(?:\s*,\s*\d+)*\s*\)\s*)*(?:-?\d+(?:\.\d+)?|"(?:[^"\\]|\\.)*"|TRUE|FALSE|NULL\(\s*DT_\w+(?:\s*,\s*\d+)*\s*\))\s*$', re.I)


@dataclass
class Trace:
    """What is known about one pipeline column."""
    sources: set[str] = field(default_factory=set)
    possible: set[str] = field(default_factory=set)
    via: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)  # why something is only possible
    notes: list[str] = field(default_factory=list)  # why something is unknown
    values: list[tuple[str, bool]] = field(default_factory=list)  # (text, is a literal): expressions that read no column
    computed: bool = False  # somewhere on the way the value is the result of an expression, not a column taken as it is

    def add(self, other: Trace) -> Trace:
        self.sources |= other.sources
        self.possible |= other.possible
        self.computed = self.computed or other.computed
        for name in ("via", "hints", "notes", "values"):
            mine = getattr(self, name)
            mine += [x for x in getattr(other, name) if x not in mine]
        return self

    def demoted(self, hint: str) -> Trace:
        """The same columns, but only as candidates: something in between may not use all of them."""
        return Trace(possible=self.sources | self.possible, via=list(self.via), hints=[hint] + [h for h in self.hints if h != hint],
                     notes=list(self.notes), computed=self.computed)


def _unescape(text: str) -> str:
    """SSIS writes '[' as _x005B_ in some properties."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), text or "")


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def named_columns(expression: str) -> list[str]:
    """Column names an SSIS expression refers to by name, in order of appearance.

    String literals, variables, type casts and function names are not columns.
    """
    text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expression)
    text = REF.sub(" ", text)
    text = re.sub(r"@\[[^\]]*\]|@\w+", " ", text)
    text = re.sub(r"\(\s*DT_\w+(?:\s*,\s*\d+)*\s*\)", " ", text)
    text = re.sub(r"\[[^\]]+\]\.(?=\[)", "", text)  # [Component].[Column]: the column is the last part
    names = []
    for m in re.finditer(r"\[([^\]]+)\]|(?<![\w.])([A-Za-z_]\w*)\b(?!\s*\()", text):
        name = m.group(1) or m.group(2)
        if m.group(2) and name.upper() in ("TRUE", "FALSE", "NULL"):
            continue
        if name not in names:
            names.append(name)
    return names


def _sql_value(expression: exp.Expr) -> tuple[str, bool]:
    """(text, is a literal) of a SQL expression that reads no column."""
    inner = expression
    while isinstance(inner, (exp.Paren, exp.Cast, exp.Neg)):
        inner = inner.this
    return _one_line(expression.sql("tsql")), isinstance(inner, (exp.Literal, exp.Null, exp.Boolean))


def _direct_tables(select: exp.Expr) -> list[exp.Table] | None:
    """The tables a SELECT reads, if it reads nothing but named tables; otherwise None."""
    if not isinstance(select, exp.Select) or select.args.get("with_") is not None:
        return None
    sources = [select.args["from_"].this] if select.args.get("from_") is not None else []
    sources += [j.this for j in select.args.get("joins") or []]
    if not sources or not all(isinstance(t, exp.Table) and t.name for t in sources):
        return None
    return sources


def _table_name(catalog: str, table: exp.Table) -> str:
    """catalog.schema.table; a three-part name in the query wins over the connection's catalog."""
    return f"{table.catalog or catalog}.{table.db or 'dbo'}.{table.name}"


def _reference_table(catalog: str, raw: str) -> str:
    """A table named in a component property: [db].[schema].[table], [schema].[table] or [table]."""
    return sqlx.table_id(catalog, sqlx.written_name(raw))


def tree_column_trace(tree: exp.Expr, column: str, catalog: str, what: str) -> Trace:
    """What a result column of a parsed query is made from.

    Certain when the query itself ties the column to a table. A column that is
    not qualified, in a query that reads several tables, comes from one of them:
    those are candidates, never sources. An expression that reads no column is
    reported with its text.
    """
    spelling: dict[str, str] = {}  # the tracer lower-cases names; give them back the spelling used in the query
    for t in tree.find_all(exp.Table):
        spelling.update({part.lower(): part for part in (t.name, t.db, t.catalog) if part})
    spelling.update({c.name.lower(): c.name for c in tree.find_all(exp.Column)})
    cte_names = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    direct = _direct_tables(tree)
    out = Trace()

    def as_written(name: str) -> str:
        return spelling.get(name.lower(), name)

    def table_of(table: exp.Table) -> str | None:
        """The table as the query writes it, or None for a temporary table."""
        if sqlx._is_temp(table):
            out.notes.append(f"{what}: reads temporary table {table.name}, which is filled elsewhere")
            return None
        return f"{as_written(table.catalog) if table.catalog else catalog}.{as_written(table.db) if table.db else 'dbo'}.{as_written(table.name)}"

    def unqualified(name: str) -> None:
        """A column the query does not tie to one table."""
        tables = sorted({t for t in map(table_of, direct or []) if t})
        if direct is None:
            out.notes.append(f"{what}: column {name} is not qualified with a table and the query reads derived tables")
        elif len(tables) == 1 and len(direct) == 1:
            out.sources.add(f"{tables[0]}.{name}")
        elif tables:
            out.possible.update(f"{t}.{name}" for t in tables)
            out.hints.append(f"{what}: the query does not say which of its {len(direct)} tables column {name} comes from; {VERIFY}")

    root: Node | None
    try:
        root = lineage(column, tree.copy(), schema=None, dialect="tsql")  # type: ignore[call-overload]  # sqlglot takes None for "no schema"; its signature does not say so
    except sqlx.SQL_ERRORS:
        root = None
    if root is None:
        # the column is not in the select list: it can only come through a star
        stars = [e for e in tree.expressions if e.is_star] if isinstance(tree, exp.Select) else []
        owners = {e.table.lower() for e in stars if isinstance(e, exp.Column) and e.table}
        if not stars or direct is None:
            return Trace(notes=[f"{what}: column {column} could not be found in the query"])
        if owners and len(owners) == len(stars):  # only qualified stars: t.*
            direct = [t for t in direct if t.alias_or_name.lower() in owners]
        unqualified(column)
        return out
    leaves = [step for step in root.walk() if not step.downstream]
    for step in root.walk():
        # A CTE or subquery on the way can compute the value (a sum, a cast) although the outer query only passes it on.
        made = step.expression.unalias() if isinstance(step.expression, exp.Alias) else step.expression
        if step.downstream and step is not root and not isinstance(made, exp.Column):
            out.computed = True
    if direct is None and any(isinstance(step.source, exp.Placeholder) for step in leaves):
        # an unqualified column in a query with derived tables: the parser cannot place it, so nothing here is certain
        return Trace(notes=[f"{what}: column {column} is not qualified with a table and the query reads derived tables"])
    for step in leaves:
        name = as_written(step.name.split(".")[-1].strip('"[]`'))
        if isinstance(step.source, exp.Table):
            table = step.source
            if not table.name:  # a table-valued function: its result is not opened
                function = table.this.name or _one_line(table.this.sql("tsql")).split("(")[0]
                out.sources.add(f"function {as_written(table.db) + '.' if table.db else ''}{function}.{name}")
            elif table.name.lower() in cte_names or name == "*":
                out.notes.append(f"{what}: column {column} could not be followed through {table.name}")
            elif table_of(table):
                out.sources.add(f"{table_of(table)}.{name}")
        elif isinstance(step.source, exp.Placeholder):
            unqualified(name)
        else:
            expression = step.expression.unalias() if isinstance(step.expression, exp.Alias) else step.expression
            if expression.find(exp.Column) is None:
                out.values.append(_sql_value(expression))
            else:
                out.notes.append(f"{what}: {_one_line(expression.sql('tsql'))[:80]} could not be tied to a table")
    return out


def query_column_trace(sql: str, column: str, catalog: str, what: str = "query") -> Trace:
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except sqlx.SQL_ERRORS:
        return Trace(notes=[f"{what}: could not be parsed"])
    return tree_column_trace(tree, column, catalog, what)


_Seen = frozenset[tuple[str, str]]  # the (lineage id, ref of the reading component) pairs on the way to the column being traced


class FlowTracer:
    """Traces the columns of one data flow."""

    def __init__(self, pkg: Package, task: Task) -> None:
        self.pkg, self.task, self.df = pkg, task, cast(DataFlow, task.dataflow)  # a tracer is made for a task that has a data flow
        self.producer: dict[str, tuple[Component, str, str, str]] = {}  # lineage id -> (component, output name, column name, external name)
        self.input_lineage: dict[str, str] = {}  # input column refId -> lineage id
        self.replacements: dict[str, list[tuple[Component, str, ColumnFacts]]] = {}  # lineage id -> [(component, column name, ColumnFacts)]: replaced in place
        self._before: dict[str, set[str]] = {}  # component ref -> refs of everything upstream of it
        for c in self.df.components.values():
            for lid, (output, name, external) in c.out_ids.items():
                self.producer[lid] = (c, output, name, external)
            for ref, name, lid, facts in c.input_columns():
                self.input_lineage[ref] = lid
                if ((c.kind == "derived" and facts.text)
                        or (c.kind in ("lookup", "fuzzy_lookup") and facts.reference_column)
                        or (c.kind in OPAQUE and facts.read_write)):
                    self.replacements.setdefault(lid, []).append((c, name, facts))

    def upstream(self, ref: str) -> set[str]:
        if ref not in self._before:
            self._before[ref] = set(upstream_components(self.df, ref)) - {ref}
        return self._before[ref]

    def trace(self, lid: str, reader: str, seen: _Seen = frozenset()) -> Trace:
        """What the column with this id holds where the component `reader` reads it."""
        if (lid, reader) in seen:
            return Trace(notes=[f"column refers back to itself: {lid[-60:]}"])
        seen = seen | {(lid, reader)}
        replaced = self._replaced(lid, reader, seen)
        if replaced is not None:
            return replaced
        hit = self.producer.get(lid)
        if hit is None:
            return Trace(notes=[f"column id not found in the data flow: {lid[-60:]}"])
        comp, output, name, external = hit
        column = comp.facts(output, name)
        cat = catalog_of(self.pkg.connections.get(comp.connection))

        if comp.kind in ("source", "file_source"):
            return self._from_source(comp, external or name, cat)
        if comp.kind in ("lookup", "fuzzy_lookup") and column.reference_column:
            return self._from_lookup(comp, column.reference_column, cat)
        if comp.kind in OPAQUE and not column.links:
            # The component computes this column in code the package does not expose. It can only use
            # the columns it reads, so those are the candidates.
            inputs = [read for _r, _n, read, _p in comp.in_lineage]
            if not inputs:
                return Trace(via=[comp.name], notes=[f"computed by {OPAQUE[comp.kind]} '{comp.name}', which reads no input columns"])
            out = self._combine(inputs, comp, seen).demoted(
                f"computed by {OPAQUE[comp.kind]} '{comp.name}' from some of the columns it reads; {VERIFY}")
            if comp.kind == "term_lookup" and comp.term_reference:
                table, term_column = comp.term_reference
                out.possible.add(f"{_reference_table(cat, _unescape(table))}.{term_column}")
            return out
        if comp.kind == "derived":
            return self._from_expression(comp, column, f"derived column '{name}' in '{comp.name}'", seen)
        if comp.kind == "union":
            refs = [read for _r, _n, read, facts in comp.input_columns() if facts.feeds == lid]  # lid: the output column being traced
            if not refs:
                return Trace(notes=[f"union '{comp.name}' maps no input to this column"])
            return self._combine(refs, comp, seen, via=False)
        links = [link for link in column.links if link != "0"]  # 0: no column
        if links:  # conversion, merge join, sort, aggregate: the property names the input column
            refs = [self.input_lineage.get(x, x) for x in links]
            return self._combine(refs, comp, seen, via=comp.kind in ("convert", "aggregate"))
        if comp.kind == "aggregate":  # an aggregate without an input column can only count rows
            return Trace(via=[comp.name], values=[(f"count of rows in '{comp.name}'", False)])
        return Trace(via=[comp.name], notes=[f"this tool does not read how '{comp.name}' ({comp.kind.replace('_', ' ')}) makes this column"])

    def _combine(self, refs: list[str], reader: Component, seen: _Seen, via: bool = True) -> Trace:
        """Everything the given columns hold where the component `reader` reads them."""
        out = Trace(via=[reader.name] if via else [])
        for ref in refs:
            out.add(self.trace(ref, reader.ref, seen))
        return out

    def _from_expression(self, comp: Component, facts: ColumnFacts, label: str, seen: _Seen) -> Trace:
        """A derived column expression: the columns it reads, or its text when it reads none."""
        raw, text = facts.expression, facts.text
        if not text:
            return Trace(via=[comp.name], notes=[f"{label} has no expression"])
        refs = REF.findall(raw)
        if refs:
            return self._combine(refs, comp, seen)
        # No column ids. SSIS writes an id for every column an expression reads, so a name in the text
        # is a column only if someone edited the package by hand: a candidate at most.
        names = named_columns(text)
        if not names:
            return Trace(via=[comp.name], values=[(_one_line(text), bool(SSIS_LITERAL.match(text)))])
        by_name = {n: read for _r, n, read, _p in comp.in_lineage}
        out = self._combine([by_name[n] for n in names if n in by_name], comp, seen).demoted(
            f"{label} names {', '.join(names)} without column ids; {VERIFY}")
        missing = [n for n in names if n not in by_name]
        if missing:
            out.notes.append(f"{label} names {', '.join(missing)}, which the component does not list as input")
        return out

    def _replaced(self, lid: str, reader: str, seen: _Seen) -> Trace | None:
        """A derived column can replace a column in place: the id stays, the value changes.

        Returns what the last replacement upstream of `reader` computes, or None if there is none.
        """
        writers = [w for w in self.replacements.get(lid, []) if w[0].ref in self.upstream(reader)]
        if not writers:
            return None
        last = [w for w in writers if all(o[0] is w[0] or o[0].ref in self.upstream(w[0].ref) for o in writers)]
        if len(last) == 1:
            return self._replacement(*last[0], seen)
        out = Trace()
        for writer in sorted(writers, key=lambda w: w[0].ref):
            out.add(self._replacement(*writer, seen))
        return out.demoted(f"replaced in {len(writers)} places whose order the data flow does not fix; {VERIFY}")

    def _replacement(self, comp: Component, name: str, facts: ColumnFacts, seen: _Seen) -> Trace:
        """The value a component writes over one of its input columns."""
        if comp.kind == "derived":
            return self._from_expression(comp, facts, f"the replacement of '{name}' in '{comp.name}'", seen)
        if facts.reference_column:
            return self._from_lookup(comp, facts.reference_column, catalog_of(self.pkg.connections.get(comp.connection)))
        # a script or custom component that may write the column: it can only use the columns it reads
        return self._combine([read for _r, _n, read, _p in comp.in_lineage], comp, seen).demoted(
            f"'{name}' can be changed by {OPAQUE[comp.kind]} '{comp.name}', which reads these columns; {VERIFY}")

    def _from_source(self, comp: Component, external: str, cat: str) -> Trace:
        found = self._from_source_as_designed(comp, external, cat)
        if comp.dynamic and (found.sources or found.possible):  # only the design-time value is in the package
            return found.demoted(f"source '{comp.name}': {comp.dynamic}; {VERIFY}")
        return found

    def _from_source_as_designed(self, comp: Component, external: str, cat: str) -> Trace:
        tables = comp_tables(self.pkg, comp)
        if comp.kind == "file_source" or not comp.query:
            if tables:
                return Trace(sources={f"{tables[0]}.{external}"})
            return Trace(notes=[f"source '{comp.name}' names no table" + (f": {comp.dynamic}" if comp.dynamic else "")])
        command = comp.query
        if sqlx.source_kind(command) == "proc":
            from .procs import called_procedure
            return Trace(sources={f"procedure {called_procedure(command) or '?'}.{external}"})
        return query_column_trace(command, external, cat, f"source '{comp.name}'")

    def _from_lookup(self, comp: Component, ref_column: str, cat: str) -> Trace:
        if comp.kind == "fuzzy_lookup":
            table = _unescape(comp.reference_table)
            if table:
                return Trace(sources={f"{_reference_table(cat, table)}.{ref_column}"}, via=[comp.name])
            return Trace(via=[comp.name], notes=[f"fuzzy lookup '{comp.name}' names no reference table"])
        if comp.reads_cache:
            return self._from_cache(comp, ref_column)
        command = comp.query
        if command:
            return Trace(via=[comp.name]).add(query_column_trace(command, ref_column, cat, f"lookup '{comp.name}'"))
        tables = comp_tables(self.pkg, comp)
        if tables:
            return Trace(sources={f"{tables[0]}.{ref_column}"}, via=[comp.name])
        return Trace(via=[comp.name], notes=[f"lookup '{comp.name}' names no reference table"])

    def _from_cache(self, comp: Component, ref_column: str) -> Trace:
        """A lookup on a cache connection reads what a Cache Transform on the same connection wrote."""
        fills = []
        for task in self.pkg.running_tasks:
            for c in (task.dataflow.components.values() if task.dataflow else []):
                if c.kind == "cache_transform" and c.connection == comp.connection:
                    for _r, name, lid, facts in c.input_columns():
                        if (facts.cache_column or name) == ref_column:
                            fills.append((task, c, lid))
        if not fills:
            return Trace(via=[comp.name], notes=[f"lookup '{comp.name}' reads cache connection '{comp.connection}', which nothing in this package fills"])
        out = Trace(via=[comp.name])
        for task, cache, lid in fills:
            tracer = self if task is self.task else FlowTracer(self.pkg, task)
            out.add(Trace(via=[cache.name]).add(tracer.trace(lid, cache.ref)))
        if len(fills) > 1:  # several transforms fill the cache: which one ran last is not in the package
            return out.demoted(f"cache connection '{comp.connection}' is filled in {len(fills)} places; {VERIFY}")
        return out

    def destination_columns(self, dest: Component) -> list[LineageRow]:
        """One row per mapped column of a destination component."""
        target = dest_table(self.pkg, dest) if dest.kind == "destination" else f"files.export.{sqlx.snake(dest.connection or dest.name)}"
        target = target or "(the destination names no table)"
        where: _Place = {"package": self.pkg.name, "task": self.task.name, "component": dest.name, "target": target,
                 "remark": f"target {dest.dynamic}" if dest.dynamic else ""}
        if not dest.in_lineage:  # the package records no column mapping for this destination: say so, do not skip it
            return [_row(column="*", found=Trace(notes=[f"destination '{dest.name}' records no column mapping"]), **where)]
        # An input column that is mapped to no table column is not written. Without any mapping
        # in the package, the pipeline column name is all there is.
        columns = dest.input_columns()
        any_mapped = any(facts.external_column for _r, _n, _l, facts in columns)
        return [_row(column=facts.external_column or name, found=self.trace(lid, dest.ref), **where)
                for _ref, name, lid, facts in columns if facts.external_column or not any_mapped]


class LineageRow(TypedDict):
    """One column that the packages write, and what is known about where its value comes from.

    Written to column_lineage.csv and, as it is, to assessment.json.
    """
    package: str
    task: str
    component: str  # "" for a column that an Execute SQL task writes
    target_table: str  # catalog.schema.table; "" when the target is not known
    target_column: str  # "*" for a row that stands for a whole statement or component
    kind: str  # copied | renamed | derived | constant | generated | procedure | uncertain | partial | unresolved
    sources: list[str]  # catalog.schema.table.column, certain
    possible_sources: list[str]  # candidates that need manual verification
    value: str  # the text of a value that is made from no column
    via: list[str]  # names of the components on the way
    note: str


class _Place(TypedDict):
    """The arguments of _row() that are the same for every column of one destination."""
    package: str
    task: str
    component: str
    target: str
    remark: str


def _row(package: str, task: str, target: str, column: str, found: Trace, plain: bool = True, component: str = "", remark: str = "") -> LineageRow:
    """A result row. The kind states how much is known; it never claims more than the trace holds."""
    real = sorted(s for s in found.sources if not s.startswith(ROUTINES))
    possible = sorted(found.possible - found.sources)
    notes = (found.hints if possible else []) + found.notes
    if possible:
        kind = "uncertain"  # at least part of the answer is a set of candidates
    elif notes:
        kind = "partial" if found.sources else "unresolved"
    elif not found.sources and not found.values:
        kind, notes = "unresolved", ["the package records nothing about where this value comes from"]
    elif not found.sources:  # made from no column: a literal, or something computed (a variable, a function, a row count)
        kind = "constant" if all(literal for _text, literal in found.values) else "generated"
    elif not real:
        kind = "procedure"  # ends at the result of a stored procedure or function, which the package does not open
    elif found.via or len(found.sources) > 1 or not plain or found.computed:
        kind = "derived"
    else:
        kind = "copied" if real[0].rsplit(".", 1)[-1].lower() == column.lower() else "renamed"
    return {"package": package, "task": task, "component": component, "target_table": target or "", "target_column": column, "kind": kind,
            "sources": sorted(found.sources), "possible_sources": possible,
            "value": "; ".join(text for text, _literal in found.values), "via": list(found.via),
            "note": "; ".join(notes + ([remark] if remark else []))}


def _with_ctes(query: exp.Expr, statement: exp.Expr) -> exp.Expr:
    """The query with the WITH clause of the statement it belongs to, so that its CTEs can be followed."""
    query = query.copy()
    if statement.args.get("with_") is not None and query.args.get("with_") is None:
        query.set("with_", statement.args["with_"].copy())
    return query


def _untraced(pkg: Package, task: Task, table: str, note: str) -> list[LineageRow]:
    """One row for a whole statement or component: it is counted, and the note says why it is not traced."""
    return [_row(pkg.name, task.name, table, "*", Trace(notes=[note]))]


def _select_rows(pkg: Package, task: Task, cat: str, table: str, select: exp.Expr, names: list[str], what: str) -> list[LineageRow]:
    """Rows for a query whose result columns are written, by position, to the named target columns."""
    first = select if isinstance(select, exp.Select) else select.find(exp.Select)
    if first is None or not names or len(first.expressions) != len(names) or any(e.is_star for e in first.expressions):
        return _untraced(pkg, task, table, f"{what}: the select list does not line up with the target columns")
    plain = [isinstance(e.unalias(), exp.Column) for e in first.expressions]
    # Give every position a name of its own that is no column's name, so that it can be traced
    # without its alias being mistaken for a column.
    positions = [f"position_{i + 1}_of_the_select_list" for i in range(len(names))]
    first.set("expressions", [exp.alias_(e.unalias(), p) for e, p in zip(first.expressions, positions, strict=True)])
    return [_row(pkg.name, task.name, table, name, tree_column_trace(select, positions[i], cat, what), plain=plain[i])
            for i, name in enumerate(names)]


def _insert_select_rows(pkg: Package, task: Task, cat: str, table: str, ast: exp.Insert) -> list[LineageRow]:
    select = _with_ctes(ast.expression, ast)
    if isinstance(ast.this, exp.Schema):
        return _select_rows(pkg, task, cat, table, select, [c.name for c in ast.this.expressions], "INSERT ... SELECT")
    # Without a column list the insert fills the table by position. The names in the select are the
    # query's, not the table's, and the table's column names are not in the package.
    first = select if isinstance(select, exp.Select) else select.find(exp.Select)
    called = [e.alias_or_name for e in first.expressions] if first is not None else []
    rows = _select_rows(pkg, task, cat, table, select, [f"(column {i + 1})" for i in range(len(called))], "INSERT ... SELECT")
    for row, name in zip(rows, called, strict=False):  # one untraced row when the select list could not be read
        said = "the INSERT names no columns and fills the table by position" + (f"; the query calls this value {name}" if name else "")
        row["note"] = "; ".join(x for x in (row["note"], said) if x)
        if row["kind"] == "renamed":  # whether the name changes cannot be said: the value is taken as it is
            row["kind"] = "copied"
    return rows


def _select_into_rows(pkg: Package, task: Task, cat: str, table: str, ast: exp.Select) -> list[LineageRow]:
    select = ast.copy()
    select.set("into", None)
    return _select_rows(pkg, task, cat, table, select, sqlx.select_columns(select) or [], "SELECT ... INTO")


def _insert_exec_rows(pkg: Package, task: Task, cat: str, raw: str) -> list[LineageRow]:
    """INSERT ... EXEC: the columns are filled, by position, from the result of a stored procedure."""
    from .procs import normalise
    target, columns, procedure = cast(sqlx.InsertExec, sqlx.insert_exec(raw))  # matched: classify() found this kind with insert_exec()
    name = normalise(procedure)
    if not columns:
        return _untraced(pkg, task, sqlx.table_id(cat, target), f"INSERT ... EXEC without a column list: loaded from the result of procedure {name}")
    return [_row(pkg.name, task.name, sqlx.table_id(cat, target), column, Trace(sources={f"procedure {name}.result column {i + 1}"}))
            for i, column in enumerate(columns)]


class _Sides:
    """The target and the sources of an UPDATE or MERGE: says where a column named in the statement comes from."""

    def __init__(self, statement: exp.Expr, table: str, target_names: list[str], sources: dict[str, exp.Expr], cat: str, what: str) -> None:
        self.statement, self.table, self.cat, self.what = statement, table, cat, what
        self.target_names = {n.lower() for n in target_names if n}
        self.sources = sources  # alias in lower case -> table or subquery the statement reads
        self.cte_names = {c.alias.lower() for c in statement.find_all(exp.CTE)}

    def of_source(self, node: exp.Expr, name: str) -> Trace:
        if isinstance(node, exp.Subquery):
            return tree_column_trace(_with_ctes(node.this, self.statement), name, self.cat, f"{self.what} source")
        if isinstance(node, exp.Table) and node.name and node.name.lower() in self.cte_names:
            query = exp.select(exp.column(name)).from_(exp.to_table(node.name))
            return tree_column_trace(_with_ctes(query, self.statement), name, self.cat, f"{self.what} source")
        if isinstance(node, exp.Table) and node.name and sqlx._is_temp(node):
            return Trace(notes=[f"{self.what} reads temporary table {node.name}, which is filled elsewhere"])
        if isinstance(node, exp.Table) and node.name:
            return Trace(sources={f"{_table_name(self.cat, node)}.{name}"})
        return Trace(notes=[f"{self.what} source is neither a table nor a query"])

    def column(self, col: exp.Column) -> Trace:
        qualifier = (col.table or "").lower()
        in_target, in_sources = qualifier in self.target_names, qualifier in self.sources
        if in_sources and not in_target:
            return self.of_source(self.sources[qualifier], col.name)
        if in_target and not in_sources:
            return Trace(sources={f"{self.table}.{col.name}"})  # the value the target row had before
        if qualifier and not in_target:
            return Trace(notes=[f"{self.what} refers to {col.sql('tsql')}, which is neither its target nor one of its sources"])
        if not self.sources:  # nothing but the target to read from
            return Trace(sources={f"{self.table}.{col.name}"})
        # a column of the target or of a source, and the statement does not say which
        candidates = Trace()
        for alias in sorted(self.sources):
            candidates.add(self.of_source(self.sources[alias], col.name))
        candidates = candidates.demoted(f"{self.what} does not say whether column {col.name} is the target's or a source's; {VERIFY}")
        candidates.possible.add(f"{self.table}.{col.name}")
        return candidates

    def assigned(self, expression: exp.Expr) -> Trace:
        """What a value in a SET list or a VALUES row is made from. A scalar subquery is traced as a query of its own."""
        out = Trace()
        subqueries = [q for q in expression.find_all(exp.Select) if q.find_ancestor(exp.Select) is None]
        for query in subqueries:
            if len(query.expressions) != 1:
                out.notes.append(f"{self.what} sets the column from a subquery with several columns")
                continue
            scalar = _with_ctes(query, self.statement)
            scalar.set("expressions", [exp.alias_(scalar.expressions[0].unalias(), "value_of_the_subquery")])
            out.add(tree_column_trace(scalar, "value_of_the_subquery", self.cat, f"{self.what} subquery"))
        columns = [c for c in expression.find_all(exp.Column) if c.find_ancestor(exp.Select) is None]
        if not columns and not subqueries:
            out.values.append(_sql_value(expression))
        for col in columns:
            out.add(self.column(col))
        return out


def _assignment_rows(pkg: Package, task: Task, table: str, sides: _Sides, assignments: list[tuple[str, exp.Expr]]) -> list[LineageRow]:
    """One row per target column of a list of (column name, expression); a column set twice is one row."""
    assigned: dict[str, list[exp.Expr]]
    spelled: dict[str, str]
    assigned, spelled = {}, {}
    for name, expression in assignments:
        spelled.setdefault(name.lower(), name)
        assigned.setdefault(name.lower(), []).append(expression)
    rows = []
    for key in sorted(assigned):
        trace = Trace()
        for expression in assigned[key]:
            trace.add(sides.assigned(expression))
        rows.append(_row(pkg.name, task.name, table, spelled[key], trace, plain=all(isinstance(e, exp.Column) for e in assigned[key])))
    return rows


def _merge_rows(pkg: Package, task: Task, cat: str, table: str, ast: exp.Merge) -> list[LineageRow]:
    """Each target column of a MERGE is set by its UPDATE and INSERT branches."""
    using, whens = ast.args.get("using"), ast.args.get("whens")
    if using is None or whens is None:
        return _untraced(pkg, task, table, "MERGE statement without a USING source or WHEN branches")
    sides = _Sides(ast, table, [ast.this.alias_or_name], {(using.alias_or_name or "").lower(): using}, cat, "MERGE")
    assignments, rows = [], []
    for when in whens.expressions:
        then = when.args.get("then")
        if isinstance(then, exp.Update):
            assignments += [(eq.this.name, eq.expression) for eq in then.expressions if isinstance(eq, exp.EQ)]
        elif isinstance(then, exp.Insert):
            cols = then.this.expressions if then.this is not None else []
            values = then.expression.expressions if then.expression is not None else []
            if cols and len(cols) == len(values):
                assignments += [(c.name, v) for c, v in zip(cols, values, strict=False)]
            else:  # nothing is skipped: say that the inserted columns cannot be named
                rows += _untraced(pkg, task, table, "MERGE inserts a row without a column list that lines up with its values")
    if not assignments and not rows:
        return _untraced(pkg, task, table, "MERGE statement sets no columns")
    return rows + _assignment_rows(pkg, task, table, sides, assignments)


def _update_rows(pkg: Package, task: Task, cat: str, table: str, ast: exp.Update) -> list[LineageRow]:
    """Each column in the SET list of an UPDATE, from the tables in its FROM clause or from the target itself."""
    target = sqlx._update_target(ast)
    from_ = ast.args.get("from_")
    read = ([from_.this] + [j.this for j in from_.this.args.get("joins") or []]) if from_ is not None else []
    sources = {node.alias_or_name.lower(): node for node in read if node is not target and node.alias_or_name}
    sides = _Sides(ast, table, [target.alias_or_name, target.name, ast.this.name], sources, cat, "UPDATE")
    assignments = [(eq.this.name, eq.expression) for eq in ast.expressions if isinstance(eq, exp.EQ)]
    if not assignments:
        return _untraced(pkg, task, table, "UPDATE statement sets no columns that could be read")
    return _assignment_rows(pkg, task, table, sides, assignments)


PARAMETER_MARK = re.compile(r"'(?:[^']|'')*'|\?")


def _command_rows(tracer: FlowTracer, comp: Component) -> list[LineageRow] | None:
    """Rows for an OLE DB command that runs UPDATE ... SET col = ? or INSERT ... VALUES (?) once per row.

    The n-th question mark is the input column the component maps to Param_n. Returns None when
    the command is something else (a procedure call, several statements).
    """
    marks = iter(range(10_000))
    command = PARAMETER_MARK.sub(lambda m: f"@parameter_{next(marks)}" if m.group() == "?" else m.group(), comp.query)
    try:
        statements = [s for s in sqlglot.parse(command, read="tsql") if s is not None]
    except sqlx.SQL_ERRORS:
        return None
    if len(statements) != 1:
        return None
    ast, pkg, task = statements[0], tracer.pkg, tracer.task
    cat = catalog_of(pkg.connections.get(comp.connection))
    mapped = {facts.external_column.lower(): lid for _r, _n, lid, facts in comp.input_columns() if facts.external_column}
    if isinstance(ast, exp.Update):
        target = sqlx._update_target(ast)
        assignments = [(eq.this.name, eq.expression) for eq in ast.expressions if isinstance(eq, exp.EQ)]
    elif isinstance(ast, exp.Insert) and isinstance(ast.this, exp.Schema) and isinstance(ast.expression, exp.Values) and len(ast.expression.expressions) == 1:
        target = ast.this.this
        values = ast.expression.expressions[0].expressions
        if len(values) != len(ast.this.expressions):
            return None
        assignments = [(c.name, v) for c, v in zip(ast.this.expressions, values, strict=False)]
    else:
        return None
    if not isinstance(target, exp.Table) or not target.name or not assignments:
        return None
    table = _table_name(cat, target)
    sides = _Sides(ast, table, [target.alias_or_name, target.name], {}, cat, f"OLE DB command '{comp.name}'")
    rows = []
    for name, expression in assignments:
        trace = Trace()
        parameters = list(expression.find_all(exp.Parameter))
        for parameter in parameters:
            lid = mapped.get(parameter.name.replace("parameter_", "param_"))
            trace.add(tracer.trace(lid, comp.ref) if lid else Trace(notes=[f"OLE DB command '{comp.name}' maps no input column to parameter {parameter.name.split('_')[-1]}"]))
        if not parameters or expression.find(exp.Column) is not None:
            trace.add(sides.assigned(expression))
        plain = isinstance(expression, exp.Parameter)
        rows.append(_row(pkg.name, task.name, table, name, trace, plain=plain, component=comp.name))
    return rows


# Any: the statement, whose class differs from kind to kind (Insert, Select, Merge, Update); the kind picks the function.
STATEMENT_TRACERS: dict[str, Callable[[Package, Task, str, str, Any], list[LineageRow]]] = {"insert_select": _insert_select_rows, "select_into": _select_into_rows, "merge": _merge_rows, "update": _update_rows}


def column_lineage(packages: list[Package]) -> list[LineageRow]:
    """One row per column that the packages write.

    Data flows: the mapped columns of every destination, and the columns an OLE DB command updates or
    inserts. Execute SQL tasks: the target columns of INSERT ... SELECT, SELECT ... INTO, MERGE, UPDATE and
    INSERT ... EXEC. A component that ends a data flow without being traced gets a single row with target
    column "*" and the reason.
    """
    rows: list[LineageRow] = []
    for pkg in packages:
        for task in pkg.running_tasks:
            if task.dataflow:
                tracer = FlowTracer(pkg, task)
                feeds_something = {source for source, _output, _target in task.dataflow.edges}
                for comp in task.dataflow.components.values():
                    written = _command_rows(tracer, comp) if comp.kind == "oledb_command" else None
                    if comp.kind in ("destination", "file_destination"):
                        rows += tracer.destination_columns(comp)
                    elif written is not None:
                        rows += written
                    elif comp.kind in OPAQUE and comp.in_lineage and comp.ref not in feeds_something:
                        note = (f"'{comp.name}' ({OPAQUE[comp.kind]}) ends the data flow with {len(comp.in_lineage)} column(s); "
                                "this tool does not read where it writes them")
                        rows.append(_row(pkg.name, task.name, "", "*", Trace(notes=[note]), component=comp.name))
            elif task.kind == "sql" and task.sql:
                cat = catalog_of(pkg.connections.get(task.connection))
                for kind, target, _srcs, ast, raw in sqlx.classify(task.sql):
                    if kind in STATEMENT_TRACERS and target and ast is not None:
                        rows += STATEMENT_TRACERS[kind](pkg, task, cat, sqlx.table_id(cat, target), ast)
                    elif kind == "insert_exec":
                        rows += _insert_exec_rows(pkg, task, cat, raw)
    return rows


def summary(rows: list[LineageRow]) -> dict[str, int]:
    kinds = Counter(r["kind"] for r in rows)
    return {"columns": len(rows),
            "traced_to_source_columns": sum(kinds[k] for k in ("copied", "renamed", "derived", "constant", "generated")),
            "ends_at_procedure": kinds["procedure"],
            "needs_verification": kinds["uncertain"],
            "partly_unresolved": kinds["partial"],
            "unresolved": kinds["unresolved"]}


def _names(column: str, wanted: str) -> bool:
    """True if `column` is the wanted column: the full name, or its end from a dot (so the catalog may be left out)."""
    column = column.lower()
    return column == wanted or column.endswith((f".{wanted}", f" {wanted}"))


def impact(rows: list[LineageRow], source_column: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Target columns made from a source column: (certainly, possibly).

    A target that is itself read by another flow is followed further. A dependency is
    certain only if every step to it is certain. Names are compared without case.
    """
    certain: set[tuple[str, str]]
    possible: set[tuple[str, str]]
    done: set[tuple[str, bool]]
    certain, possible, done = set(), set(), set()
    todo = [(source_column.lower(), True)]
    while todo:
        wanted, sure = todo.pop()
        if (wanted, sure) in done:
            continue
        done.add((wanted, sure))
        for r in rows:
            direct = any(_names(s, wanted) for s in r["sources"])
            if r["target_column"] == "*" or not (direct or any(_names(s, wanted) for s in r["possible_sources"])):
                continue
            target = (r["target_table"], r["target_column"])
            (certain if sure and direct else possible).add(target)
            todo.append((f"{target[0]}.{target[1]}".lower(), sure and direct))
    return sorted(certain), sorted(possible - certain)


def is_known_column(rows: list[LineageRow], source_column: str) -> bool:
    """True if the column is read anywhere in the traced lineage."""
    wanted = source_column.lower()
    return any(_names(s, wanted) for r in rows for s in r["sources"] + r["possible_sources"])


def write_csv(rows: list[LineageRow], path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["package", "task", "component", "target_table", "target_column", "kind", "sources", "possible_sources", "value", "via", "note"])
        for r in rows:
            w.writerow([safetext.csv_cell(cell) for cell in (
                r["package"], r["task"], r["component"], r["target_table"], r["target_column"], r["kind"], "; ".join(r["sources"]),
                "; ".join(r["possible_sources"]), r["value"], "; ".join(r["via"]), r["note"])])

"""Generate a draft dbt project from the assessed SSIS estate."""
from __future__ import annotations

import re
import textwrap
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast, overload

import sqlglot
import yaml
from sqlglot import exp

from . import reconcile, safetext, sqlx, ssisexpr, standin
from .assess import (
    WEIGHTS,
    Assessment,
    Writer,
    catalog_of,
    comp_tables,
    component_key,
    is_reject_path,
)
from .dtsx import ColumnType, Component, DataFlow, Package, Task

AGG = {"count": "count({c})", "count all": "count(*)", "count distinct": "count(distinct {c})", "sum": "sum({c})", "avg": "avg({c})",
       "min": "min({c})", "max": "max({c})"}  # dtsx.Aggregation.function -> SQL
# SSIS type code -> generic SQL type. Only codes whose meaning is the same on every target are listed: a code
# that is not here (a time of day, a timestamp with offset) makes the step manual work, it is not cast to text.
DTYPES = {"i1": "smallint", "i2": "smallint", "i4": "int", "i8": "bigint", "r4": "float", "r8": "float", "numeric": "numeric(18,4)",
          "cy": "numeric(19,4)", "bool": "boolean", "dbDate": "date", "dbTimeStamp": "timestamp", "date": "timestamp",
          "ui1": "smallint", "ui2": "int", "ui4": "bigint", "ui8": "numeric(20,0)", "decimal": "numeric(29,4)", "guid": "uuid",
          "dbTimeStamp2": "timestamp", "bytes": "bytea", "image": "bytea"}
TEXT_TYPES = ("str", "wstr", "text", "nText", "")  # "": the package states no type
RANK = {"auto": 0, "dropped": 0, "ingest": 1, "orchestration": 1, "review": 1, "manual": 2}
STATUS = {0: "AUTO", 1: "REVIEW", 2: "MANUAL WORK NEEDED"}


SOURCE_PROBLEMS = {
    "source_proc": "calls a stored procedure, whose body is not in the package",
    "source_unparsed": "has SQL that could not be parsed",
    "source_dynamic": "gets its table or query from a variable at run time",
}


def ind(s: str, n: int = 4) -> str:
    return textwrap.indent(s, " " * n)


Cte = tuple[str, str]  # (name, SQL)
# A dbt data test on a column: a name such as "unique", or {"relationships": {"arguments": {...}, "config": {...}}}.
DbtTest = str | dict[str, dict[str, dict[str, str]]]
Config = dict[str, str | list[str] | None]  # the arguments of a model's config(): materialized, unique_key
StepKey = tuple[str, str | None]  # (component ref, output the path leaves through; None where the output makes no difference)
# A warn-level test that replaces a reject file: (test name, package, task, file destination, CTEs, last CTE, notes).
SingularTest = tuple[str, str, str, str, list[Cte], str, list[str]]
Yaml = dict[str, Any]  # a mapping that is written to a YAML file as it is: its values are whatever YAML can hold


class Extras(TypedDict, total=False):
    """What a data flow says about its model beyond the SQL."""
    scd: dict[str, list[str]]  # slowly changing dimension: role (key | type1 | type2 | fixed) -> columns
    self_ref: str  # name of the lookup that reads the model's own table


class Source(TypedDict):
    """The tables of one dbt source, as they are written to _sources.yml."""
    database: str | None  # None for landed files
    schema: str
    tables: set[str]


# What Flow.result() returns: (ctes, last cte, column names or None, notes, tests, rank, extras).
FlowResult = tuple[list[Cte], str, list[str] | None, list[str], list[tuple[str, DbtTest]], int, Extras]


@dataclass
class Model:
    """One draft dbt model: the SQL it is made of and what a person still has to do."""
    name: str
    folder: str  # staging | intermediate | marts
    package: str  # the SSIS package and task it was converted from
    task: str
    table: str  # the table whose load it replaces, as catalog.schema.table
    config: Config = field(default_factory=lambda: {"materialized": "table"})
    ctes: list[Cte] = field(default_factory=list)  # [(name, SQL)], in order
    last: str = ""  # the CTE the model selects from
    cols: list[str] | None = None  # its column names; None when they are not known
    final_cols: list[tuple[str, str]] = field(default_factory=list)  # [(pipeline column, table column)] from the destination's mapping
    col_types: dict[str, str] = field(default_factory=dict)  # column -> SSIS type code or check class, where known
    key: list[str] = field(default_factory=list)  # columns that identify a row, where the package says so
    gap_cols: list[str] = field(default_factory=list)  # select expressions for columns other models read but the flow does not make
    tests: list[tuple[str, DbtTest]] = field(default_factory=list)  # [(column, dbt test)]
    notes: list[str] = field(default_factory=list)  # open points, written as TODO lines
    rank: int = 0  # 0 AUTO, 1 REVIEW, 2 MANUAL WORK NEEDED
    extras: Extras = field(default_factory=Extras)  # "scd": roles of a slowly changing dimension; "self_ref": lookup on its own table


@dataclass
class Step:
    """One component on the path being built, and what reaches it."""
    c: Component  # the component
    ref: str
    out: str | None  # the output the path leaves the component through
    key: StepKey  # what the CTE is remembered under
    ups: list[str]  # CTE names of everything that feeds the component, in the order of the package's paths
    prev: str | None  # the first of them
    pcols: list[str] | None  # its column names; None when they are not known
    cat: str  # catalog of the component's connection
    wkey: str  # scoring key, shared with the assessment


class Flow:
    """The chain of CTEs for one path of a data flow. One method per kind of component."""

    PASS_THROUGH = ("sort", "multicast", "rowcount")  # do not change the rows a set-based model reads

    ctes: list[Cte]
    notes: list[str]
    tests: list[tuple[str, DbtTest]]
    extras: Extras
    names: dict[StepKey | tuple[str, StepKey], str]  # what a CTE is remembered under -> its name
    cols_of: dict[str, list[str] | None]  # CTE name -> its column names; None when they are not known
    used: set[str]

    def __init__(self, gen: Generator, pkg: Package, task: Task, me: str) -> None:
        self.gen, self.pkg, self.task, self.df, self.me = gen, pkg, task, cast(DataFlow, task.dataflow), me  # a Flow is built for a task that has a data flow
        self.q, self.sqltype, self.placeholder, self.dialect = gen.q, gen.sqltype, gen.placeholder, gen.dialect
        self.ctes, self.notes, self.tests, self.extras = [], [], [], {}
        self.names, self.cols_of, self.rank, self.used = {}, {}, 0, set()
        self.walking: set[StepKey] = set()  # the steps being built right now, to notice components that feed each other
        self.handlers = {"source": self.source, "file_source": self.file_source, "derived": self.derived, "lookup": self.lookup,
                         "split": self.split, "aggregate": self.aggregate, "convert": self.convert, "union": self.union, "sort": self.sort,
                         "merge_join": self.merge_join, "scd": self.dimension}

    def result(self, end_ref: str, end_out: str | None) -> FlowResult:
        """(ctes, last_cte, cols, notes, tests, rank, extras) for the chain ending at end_ref."""
        last = self.build(end_ref, end_out)
        return self.ctes, last, self.cols_of.get(last), self.notes, self.tests, self.rank, self.extras

    # ---- bookkeeping
    def add(self, key: StepKey | tuple[str, StepKey], name: str, sql: str, cols: list[str] | None) -> str:
        """Add a CTE and return its name, which is unique in the model and a plain identifier."""
        n = sqlx.snake(name)
        if not sqlx.is_plain_identifier(n, self.dialect):  # a CTE name must not start with a digit or be a reserved word
            n = f"step_{n}"
        base, i = n, 2
        while n in self.used:
            n, i = f"{base}_{i}", i + 1
        self.used.add(n)
        self.ctes.append((n, sql))
        self.names[key], self.cols_of[n] = n, cols
        return n

    def manual(self, note: str | None = None) -> None:
        """The model cannot be right as generated."""
        if note:
            self.notes.append(note)
        self.rank = 2

    def conv(self, sql: str, cat: str) -> tuple[str, exp.Expr | str]:
        """T-SQL of a component -> target SQL. A statement that could not be converted makes the model manual work."""
        before = len(self.notes)
        out, tree = self.gen.conv(sql, cat, self.me, self.notes)
        if self.gen.conv_failed:
            self.manual()
        elif len(self.notes) > before:  # a parameter to set, an operator that may mean something else
            self.rank = max(self.rank, 1)
        return out, tree

    def resolve(self, tid: str) -> str:
        return self.gen.resolve(tid, self.me)

    # ---- walking the path
    def build(self, ref: str, out: str | None = None) -> str:
        """Name of the CTE that holds the rows leaving component `ref` through output `out`."""
        c = self.df.components[ref]
        redirect = c.kind == "lookup" and c.lookup.no_match == "redirect"
        failed_rows = out is not None and out in c.error_outputs
        key = (ref, out if c.kind in ("split", "aggregate") or redirect or failed_rows else None)
        if key in self.names:
            return self.names[key]
        if key in self.walking:  # the path came back to a component it is still building: the flow is a loop
            self.manual(f"'{c.name}' is fed by its own output through other components: a data flow cannot be a loop, the path is cut here")
            return self.add(("loop", key), f"{c.name} loop", self.placeholder([], f"'{c.name}' is part of a loop of components"), None)
        self.walking.add(key)
        try:
            return self._build(c, ref, out, key, failed_rows)
        finally:
            self.walking.discard(key)

    def _build(self, c: Component, ref: str, out: str | None, key: StepKey, failed_rows: bool) -> str:
        ups = [self.build(a, o) for a, o in self.df.upstream(ref)]
        prev = ups[0] if ups else None
        s = Step(c, ref, out, key, ups, prev, self.cols_of.get(prev), catalog_of(self.pkg.connections.get(c.connection)), component_key(c))  # type: ignore[arg-type]  # prev is None for a component without input: None is no key
        self.rank = max(self.rank, RANK[WEIGHTS[s.wkey][1]])
        dyn = sorted(k for k in self.task.prop_expressions if k.startswith(f"[{c.name}]."))
        if dyn:
            self.manual(f"'{c.name}': {', '.join(dyn)} is set by an expression at run time; the design-time value was used")
        if c.dynamic:
            self.manual(f"'{c.name}': {c.dynamic}")
        if failed_rows and not (c.kind == "lookup" and prev is not None):
            return self.failed_rows(s)
        if c.kind in ("source", "file_source"):
            return self.handlers[c.kind](s)
        if prev is None:
            self.manual(f"'{c.name}' has no input in the package: connect it to a source")
            expected = [(nm, c.in_types.get(nm, "")) for nm, _p in c.in_cols]
            return self.add(key, c.name, self.placeholder(expected, f"'{c.name}' has no input in the package"), [nm for nm, _dt in expected] or None)
        if c.kind in self.PASS_THROUGH and not c.removes_duplicates:
            self.names[key] = prev
            return prev
        return self.handlers.get(c.kind, self.unconverted)(s)

    # ---- one handler per kind of component. Each returns the name of the CTE it added.
    def failed_rows(self, s: Step) -> str:
        """The path leaves the component through its error output: the rows it failed on at run time.

        Which rows fail (a truncation, a conversion error) is not in the package, so the step is a
        typed, empty placeholder and the model is manual work. A lookup is the exception and is
        handled by its own method: nearly all of its failures are rows without a match.
        """
        c = s.c
        columns = [(x[0], x[1]) for o in c.outputs for x in o.columns] if c.kind in ("source", "file_source") else [(n, "") for n in s.pcols or []]
        reason = f"rows that '{c.name}' failed on at run time (its error output '{s.out}') cannot be derived from the package"
        self.manual(f"{reason}: replace the placeholder with the rule that finds those rows")
        return self.add(s.key, f"{c.name} errors", self.placeholder(columns, reason), [n for n, _dt in columns] or None)

    def sort(self, s: Step) -> str:
        """A sort that removes rows with duplicate sort values. A plain sort never gets here."""
        c, keys = s.c, s.c.sort_keys
        if not keys or not s.pcols:
            self.manual(f"sort '{c.name}' removes rows with duplicate sort values, but its "
                        + ("sort keys" if not keys else "incoming columns") + " are not known: rows pass through with their duplicates")
            self.names[s.key] = cast(str, s.prev)  # a CTE: _build() calls no handler but a source's without one
            return cast(str, s.prev)
        by = ", ".join(self.q(k) for k in keys)
        self.notes.append(f"sort '{c.name}' removes rows with duplicate sort values: one row per ({', '.join(keys)}) is kept. "
                          "SSIS does not define which one, and neither does this model: if it matters, order by a column that decides")
        kept = ind(",\n".join(self.q(n) for n in s.pcols))
        sql = (f"select\n{kept}\nfrom (\n    select\n        *,\n"
               f"        row_number() over (partition by {by} order by {by}) as row_in_sort_key\n    from {s.prev}\n) as numbered\nwhere row_in_sort_key = 1")
        return self.add(s.key, c.name, sql, s.pcols)

    def source(self, s: Step) -> str:
        c = s.c
        out_cols = [(x[0], x[1]) for o in c.outputs for x in o.columns]
        if s.wkey in SOURCE_PROBLEMS:
            raw = " ".join(c.query.split())[:200]
            self.notes.append(f"source '{c.name}' {SOURCE_PROBLEMS[s.wkey]}: replace the placeholder with a model or source that returns its columns")
            sql = self.placeholder(out_cols, f"source '{c.name}' {SOURCE_PROBLEMS[s.wkey]}" + (f"; original: {raw}" if raw else ""))
            return self.add(s.key, c.name, sql, [n for n, _dt in out_cols] or None)
        if c.query:
            sql, tree = self.conv(c.query, s.cat)
            cols = sqlx.select_columns(tree) if not isinstance(tree, str) else None
        else:
            tid = comp_tables(self.pkg, c)[0]
            cols = [n for n, _dt in out_cols] or None
            sql = f"select {', '.join(self.q(x) for x in cols) if cols else '*'}\nfrom {self.resolve(tid)}"
        return self.add(s.key, c.name, sql, cols)

    def file_source(self, s: Step) -> str:
        c = s.c
        tid = comp_tables(self.pkg, c)[0]
        self.notes.append(f"'{c.name}' reads a file: land it in a table with an ingestion step first (source {tid.split('.')[-1]})")
        cols = [x[0] for o in c.outputs for x in o.columns] or None
        return self.add(s.key, c.name, f"select *\nfrom {self.resolve(tid)}", cols)

    def derived(self, s: Step) -> str:
        c, prev, pcols = s.c, s.prev, s.pcols
        exprs, new, replaced = [], [], {}

        def tr(name: str, raw: str) -> str:
            sql, ok, why = ssisexpr.translate_expr_ex(raw, self.dialect)
            if not ok:
                self.manual(f"expression for {name} needs review ({'; '.join(why)}): {raw}")
            return sql

        for made in c.derivations:
            if made.replaces:  # "replace column": the expression sits on the input column
                replaced[made.column] = tr(made.column, made.expression)
            else:
                if not made.expression:
                    self.manual(f"derived column {made.column} in '{c.name}' has no expression in the package: generated as NULL")
                exprs.append(f"{tr(made.column, made.expression or 'null')} as {self.q(made.column)}")
                new.append(made.column)
        if replaced and pcols:
            base = [f"{replaced[n]} as {self.q(n)}" if n in replaced else self.q(n) for n in pcols]
            return self.add(s.key, c.name, "select\n" + ind(",\n".join(base + exprs)) + f"\nfrom {prev}", pcols + new)
        if replaced:  # column list unknown, so the old column cannot be removed safely
            exprs += [f"{sql} as {self.q(n + '__replaced')}" for n, sql in replaced.items()]
            self.manual(f"'{c.name}' replaces {', '.join(replaced)} in place, but the incoming column list is unknown: "
                        "the new values are in <column>__replaced; swap them in by hand")
        return self.add(s.key, c.name, "select\n    *,\n" + ind(",\n".join(exprs)) + f"\nfrom {prev}", (pcols + new) if pcols else None)

    def lookup(self, s: Step) -> str:
        c, prev, pcols = s.c, s.prev, s.pcols
        lookup = c.lookup
        joins, copies, no_match = list(lookup.joins), list(lookup.copies), lookup.no_match
        rt = comp_tables(self.pkg, c)
        if s.wkey == "lookup_cache":
            ref_cols = list(dict.fromkeys([b for _a, b in joins] + [b for _a, b in copies]))
            self.notes.append(f"lookup '{c.name}' reads cache connection '{c.connection}', which a Cache Transform fills at run time: "
                              "replace the placeholder with the model that holds those rows")
            ref_sql = "(\n" + ind(self.placeholder([(b, "") for b in ref_cols], f"reference rows of cache connection '{c.connection}'")) + "\n)"
        elif c.query:
            rsql, _ = self.conv(c.query, s.cat)
            ref_sql = "(\n" + ind(rsql) + "\n)"
        elif rt:
            ref_sql = self.resolve(rt[0])
        else:
            self.manual(f"lookup '{c.name}': reference table not found in the package")
            ref_sql = "(\n" + ind(self.placeholder([(b, "") for _a, b in joins + copies], f"reference rows of lookup '{c.name}'")) + "\n)"
        if "{{ this }}" in ref_sql:
            # the flow looks up its own target ("only new rows"): the target is empty on the first run
            ref_cols = list(dict.fromkeys([b for _a, b in joins] + [b for _a, b in copies]))
            empty = "(\n" + ind(self.placeholder([(b, "") for b in ref_cols], "first run: the target does not exist yet")) + "\n)"
            ref_sql = "{% if is_incremental() %}" + ref_sql + "{% else %}" + empty + "{% endif %}"
            self.extras["self_ref"] = c.name
        if not joins:
            self.manual(f"lookup '{c.name}': join columns not found in the package")
        on = " and ".join(f"p.{self.q(a)} = r.{self.q(b)}" for a, b in joins) or "1 = 1 /* TODO join keys */"
        through_errors = s.out is not None and s.out in c.error_outputs
        if through_errors or (no_match == "redirect" and s.out is not None and "no match" in s.out.lower()):
            # rows that found no reference row leave through the no-match output, or through the error output
            where = f"\nwhere r.{self.q(joins[0][1])} is null" if joins else "\nwhere 1 = 0 /* TODO no-match rows need the join keys */"
            if through_errors:
                self.notes.append(f"lookup '{c.name}': its error output is generated as the rows without a match. "
                                  "Rows it failed on for another reason (a truncated value) are not in it")
                self.rank = max(self.rank, 1)
            return self.add(s.key, f"{c.name} no match", f"select\n    p.*\nfrom {prev} as p\nleft join {ref_sql} as r\n    on {on}{where}", pcols)
        sel = "".join(f",\n    r.{self.q(b)} as {self.q(a)}" for a, b in copies)
        if no_match in ("redirect", "error_output"):
            # unmatched rows leave through another output, so only matched rows continue on this path
            if no_match == "error_output":
                self.notes.append(f"lookup '{c.name}' sent unmatched rows to its error output: they are dropped here; add a test if they matter")
            sql = f"select\n    p.*{sel}\nfrom {prev} as p\ninner join {ref_sql} as r\n    on {on}"
        else:
            # "ignore": unmatched rows continue with NULLs (warn). "fail": every row had to match (error).
            if len(rt) == 1 and rt[0] in self.gen.by_table and len(joins) == 1:
                rel = {"arguments": {"to": "ref('%s')" % self.gen.by_table[rt[0]].model, "field": joins[0][1]}}
                if no_match == "ignore":
                    rel["config"] = {"severity": "warn"}
                self.tests.append((joins[0][0], {"relationships": rel}))
            elif no_match == "fail" and joins:
                # SSIS stopped the package on a row without a match; a left join lets it through with NULLs
                self.notes.append(f"lookup '{c.name}' failed the package when a row found no match. No test could be generated for that here: "
                                  f"add a relationships test on {', '.join(a for a, _b in joins)}, or the model passes such rows with NULLs")
                self.rank = max(self.rank, 1)
            sql = f"select\n    p.*{sel}\nfrom {prev} as p\nleft join {ref_sql} as r\n    on {on}"
        return self.add(s.key, c.name, sql, (pcols + [a for a, _ in copies]) if pcols else None)

    def split(self, s: Step) -> str:
        c = s.c
        conds = []
        for output, raw in c.conditions:
            sql, ok, why = ssisexpr.translate_expr_ex(raw, self.dialect)
            if not ok:
                self.rank = 2
                self.notes.append(f"split condition '{output}' needs review ({'; '.join(why)}): {raw}")
            conds.append((output, sql))
        # SSIS tests the conditions in order and sends a row to the first output whose condition it meets;
        # a row that meets none goes to the default output. "None of these is true" is written as a case
        # expression, so that a condition that is NULL counts as not met on every target.
        def none_of(conditions: list[str]) -> str:
            return "case when " + " or ".join(f"({sql})" for sql in conditions) + " then 1 else 0 end = 0"

        position = next((i for i, (output, _sql) in enumerate(conds) if output == s.out), None)
        if position is None:  # the default output
            where = none_of([sql for _output, sql in conds]) if conds else "1 = 1"
        else:
            earlier = [sql for _output, sql in conds[:position]]
            where = f"({conds[position][1]})" + (f"\n    and {none_of(earlier)}" if earlier else "")
        return self.add(s.key, f"{c.name} {s.out or ''}", f"select *\nfrom {s.prev}\nwhere {where}", s.pcols)

    def aggregate(self, s: Step) -> str:
        c = s.c
        # An Aggregate can have several outputs, each with its own grouping: the path says which one it leaves through.
        outputs = list(dict.fromkeys(agg.output for agg in c.aggregations))
        mine = [agg for agg in c.aggregations if agg.output == s.out]
        if not mine:
            mine = c.aggregations
            if len(outputs) > 1:
                self.manual(f"aggregate '{c.name}' has {len(outputs)} outputs and the package does not say which one this path leaves through: "
                            "the columns of all of them are in one query; split it by hand")
        groups, aggs = [], []
        for agg in mine:
            if agg.function == "group by" and agg.source:
                groups.append((agg.source, agg.column))
            elif agg.function == "count all":
                aggs.append((AGG[agg.function], agg.column))
            elif agg.function in AGG and agg.source:
                aggs.append((AGG[agg.function].format(c=self.q(agg.source)), agg.column))
            elif agg.function in AGG or agg.function == "group by":  # the input column is not stated: do not guess it from the output name
                aggs.append((f"null /* TODO {safetext.in_comment(agg.function)} of which column? */", agg.column))
                self.manual(f"aggregate '{c.name}': the package does not say which input column {agg.column} ({agg.function}) is computed from")
            else:  # a function this tool does not know: say so, do not put a sum in its place
                source = agg.source or agg.column
                aggs.append((f"null /* TODO aggregation {safetext.in_comment(f'{agg.function} of {source}')} */", agg.column))
                self.manual(f"aggregate '{c.name}': column {agg.column} uses an aggregation this tool does not know ({agg.function})")
        sel = [f"{self.q(src)} as {self.q(n)}" if src != n else self.q(src) for src, n in groups] + [f"{a} as {self.q(n)}" for a, n in aggs]
        sql = "select\n" + ind(",\n".join(sel)) + f"\nfrom {s.prev}" + ("\ngroup by " + ", ".join(self.q(src) for src, _ in groups) if groups else "")
        return self.add(s.key, c.name if len(outputs) < 2 else f"{c.name} {s.out or ''}", sql, [n for _s, n in groups] + [n for _a, n in aggs])

    def convert(self, s: Step) -> str:
        c, pcols = s.c, s.pcols
        ex, new = [], []
        for made in c.conversions:
            if made.code not in DTYPES and made.code not in TEXT_TYPES:  # never cast to text without saying so
                self.manual(f"data conversion '{c.name}': column {made.column} is converted to SSIS type '{made.code}', "
                            "which this tool has no target type for: it is cast to text here; choose the type by hand")
            ex.append(f"cast({self.q(made.source)} as {self.sqltype(made.code, c.stated_type(made.output, made.column))}) as {self.q(made.column)}")
            new.append(made.column)
        return self.add(s.key, c.name, "select\n    *,\n" + ind(",\n".join(ex)) + f"\nfrom {s.prev}", (pcols + new) if pcols else None)

    def union(self, s: Step) -> str:
        """Union All maps each input's columns to its output columns by name; unmapped ones are NULL."""
        c = s.c
        out_cols = [(nm, dt, c.stated_type(o.name, nm)) for o in c.outputs for nm, dt, _p in o.columns]
        branches, mapped_all = [], bool(out_cols)
        for (a, o), u in zip(self.df.upstream(s.ref), s.ups, strict=True):
            mapping = c.union_mapping(self.df.edge_inputs.get((a, o, s.ref)))
            if out_cols and mapping:
                sel = [(self.q(mapping[nm]) if mapping[nm] == nm else f"{self.q(mapping[nm])} as {self.q(nm)}") if nm in mapping
                       else f"cast(null as {self.sqltype(dt, stated)}) as {self.q(nm)}" for nm, dt, stated in out_cols]
                branches.append("select\n" + ind(",\n".join(sel)) + f"\nfrom {u}")
            else:
                mapped_all = False
                branches.append(f"select * from {u}")
        return self.add(s.key, c.name, "\nunion all\n".join(branches), [nm for nm, _dt, _stated in out_cols] if mapped_all else s.pcols)

    def merge_join(self, s: Step) -> str:
        c, ups, prev = s.c, s.ups, s.prev
        join = c.merge_join
        arrives = {self.df.edge_inputs.get((a, o, s.ref)): u for (a, o), u in zip(self.df.upstream(s.ref), ups, strict=True)}
        sided = len(ups) == 2 and bool(join.left) and join.left in arrives and join.right in arrives
        # the left input is the one a left join keeps; without the input names the order of the paths is all there is
        left, right = (arrives[join.left], arrives[join.right]) if sided else (prev, ups[1] if len(ups) > 1 else prev)
        if sided and join.keys:
            # SSIS joins on the first sort key columns of the two inputs, and the package states them
            compare = "is not distinct from" if join.nulls_match else "="
            on = " and ".join(f"a.{self.q(a)} {compare} b.{self.q(b)}" for a, b in join.keys)
            if join.nulls_match:
                self.notes.append(f"merge join '{c.name}': a NULL key matches a NULL key, as in SSIS (is not distinct from"
                                  + (", which needs SQL Server 2022 or later" if self.dialect == "tsql" else "") + "); use = if the keys are never NULL")
        else:
            # the join condition is a TODO, so the model cannot be right as generated
            unfed = [name for name in (join.left, join.right) if name and name not in arrives]
            if unfed:
                self.manual(f"merge join '{c.name}': nothing is connected to its {' and '.join(unfed)} in the package: connect it, then fill in the join")
            else:
                self.manual(f"merge join '{c.name}': join keys come from the upstream sort order and must be filled in")
            on = "1 = 1 /* TODO join keys */"
        if sided and join.columns:
            made = [f"{'a' if side == 'left' else 'b'}.{self.q(source)}" + (f" as {self.q(name)}" if source != name else "") for name, side, source in join.columns]
            select, out_cols = "select\n" + ind(",\n".join(made)), [name for name, _side, _source in join.columns]
        else:
            select, out_cols = "select a.*, b.*", None
        if not join.join_type:
            self.manual(f"merge join '{c.name}': the package holds a join type this tool does not know: written as an inner join; choose the join by hand")
        return self.add(s.key, c.name, f"{select}\nfrom {left} as a\n{join.join_type or 'inner'} join {right} as b\n    on {on}", out_cols)

    def dimension(self, s: Step) -> str:
        """Slowly changing dimension: the rows pass through; the history is kept by a snapshot of the model."""
        roles = s.c.dimension_roles
        self.extras["scd"] = {"key": list(roles.key), "type1": list(roles.type1), "type2": list(roles.type2), "fixed": list(roles.fixed)}
        for k in roles.key:
            if len(roles.key) == 1:  # a column of a composite key is not unique by itself
                self.tests.append((k, "unique"))
            self.tests.append((k, "not_null"))
        if len(roles.key) > 1:
            self.notes.append(f"the business key is the combination ({', '.join(roles.key)}): add a test that the combination is unique")
        if not roles.key:
            self.manual(f"slowly changing dimension '{s.c.name}' names no business key column: the snapshot cannot be generated")
        self.notes.append(f"slowly changing dimension: history columns {list(roles.type2)} are tracked by snapshot {self.me}_snapshot; "
                          f"this model holds current values. Decide whether consumers read the model or the snapshot")
        self.names[s.key] = cast(str, s.prev)  # a CTE: _build() calls no handler but a source's without one
        return cast(str, s.prev)

    def unconverted(self, s: Step) -> str:
        """Script component, OLE DB command, custom or unknown component: say so, and let the rows pass."""
        c, prev, pcols = s.c, s.prev, s.pcols
        n = c.script_lines
        self.notes.append(f"'{c.name}' ({c.kind.replace('_', ' ')}{f', {n} lines' if n else ''}) could not be converted: rows pass through unchanged until its logic is ported")
        # columns the component adds are declared in the package: emit them as typed nulls so later steps still compile
        have = {x.lower() for x in pcols or []}
        added = list(dict.fromkeys((nm, dt, c.stated_type(o.name, nm)) for o in c.outputs for nm, dt, _p in o.columns if nm and nm.lower() not in have))
        extra = "".join(f",\n    cast(null as {self.sqltype(dt, stated)}) as {self.q(nm)}" for nm, dt, stated in added)
        if added:
            self.notes.append(f"'{c.name}' adds column(s) {', '.join(nm for nm, _dt, _stated in added)}: emitted as nulls")
        return self.add(s.key, c.name, f"-- TODO port '{safetext.in_comment(c.name)}' by hand; rows currently pass through unchanged\nselect\n    *{extra}\nfrom {prev}",
                        (pcols + [nm for nm, _dt, _stated in added]) if pcols else None)


class Generator:
    models: list[Model]
    snapshots: list[tuple[str, dict[str, list[str]]]]  # (model, roles of its slowly changing dimension)
    tests: list[SingularTest]
    vars: dict[str, None]  # the dbt vars the project reads; none has a value

    def __init__(self, packages: list[Package], result: Assessment, dialect: str = "fabric", table_classes: reconcile.ColumnClasses | None = None) -> None:
        """table_classes: column classes from the tables' DDL, as reconcile.classes_from_ddl returns them."""
        self.pk = {p.name: p for p in packages}
        self.result = result
        self.dialect = dialect
        self.table_classes = table_classes or {}
        self.by_table: dict[str, Writer] = {}
        for w in result["writers"]:
            self.by_table.setdefault(w.table, w)
        self.sources: dict[str, Source] = {}
        self.staging: dict[tuple[str, str], str] = {}  # (source name, table) -> staging model name
        self.required: defaultdict[str, set[str]] = defaultdict(set)
        self.models, self.snapshots, self.tests, self.vars = [], [], [], {}

    def q(self, name: str) -> str:
        """Column name as it must be written in the target dialect (quoted when it is not a plain identifier)."""
        if sqlx.is_plain_identifier(name or "", self.dialect):
            return name
        return exp.to_identifier(name or "", quoted=True).sql(dialect=self.dialect)

    def sqltype(self, ssis_type: str, stated: ColumnType | None = None) -> str:
        """Target-dialect type for an SSIS column type; text when the type is unknown.

        stated: the column's full type from the package (dtsx.ColumnType). Its length, precision
        and scale are used; without it a number gets the widest common shape and text no length.
        """
        generic = DTYPES.get(ssis_type, "varchar")
        if stated is not None and stated.code == ssis_type:
            if ssis_type == "numeric" and stated.precision:
                generic = f"numeric({stated.precision},{stated.scale})"
            elif ssis_type == "decimal":  # DT_DECIMAL holds 29 digits; the package states the scale
                generic = f"numeric(29,{stated.scale})"
            elif ssis_type in ("str", "wstr") and stated.length:
                generic = f"varchar({stated.length})"
        return sqlx.render_type(generic, self.dialect)

    def placeholder(self, cols: list[tuple[str, str]], comment: str) -> str:
        """A CTE body with the right column names and types and no rows."""
        body = ",\n".join(f"cast(null as {self.sqltype(dt)}) as {self.q(n)}" for n, dt in cols) or "1 as todo_missing_columns"
        return f"-- TODO {safetext.in_comment(comment)}\nselect\n{ind(body)}\nfrom (select 1 as one) as todo\nwhere 1 = 0"

    # ------------------------------------------------------------ resolving
    def resolve(self, tid: str, me: str | None = None) -> str:
        w = self.by_table.get(tid)
        if w is not None:
            return "{{ this }}" if w.model == me else "{{ ref('%s') }}" % w.model
        cat, schema, name = sqlx.TableId.parse(tid)
        if cat == "files":
            sname, db = "landing", None
        else:
            sname, db = f"{sqlx.snake(cat)}_{sqlx.snake(schema)}", cat
        return "{{ ref('%s') }}" % self.staging_model(sname, db, schema, name)

    def known_classes(self) -> reconcile.ColumnClasses:
        """Check class of every table column whose type is stated: source metadata and destination mappings in the
        packages, and the tables' DDL when it was given. The DDL wins: it is the table as it is."""
        if not hasattr(self, "_known_classes"):
            known = {t: {c.lower(): reconcile.class_of_sql_type(typ) for c, typ in cols.items() if typ}
                     for t, cols in standin.source_columns(list(self.pk.values())).items()}
            for pkg in self.pk.values():
                for t in pkg.running_tasks:
                    for c in (t.dataflow.components.values() if t.dataflow else []):
                        if c.kind == "destination" and c.col_map and c.table_name:
                            tid = sqlx.table_id(catalog_of(pkg.connections.get(c.connection)), sqlx.written_name(c.table_name)).lower()
                            known.setdefault(tid, {}).update({e.lower(): reconcile.type_class(dt) for _p, e, dt in c.col_map if reconcile.type_class(dt) != "other"})
            # A DDL script that names no catalog describes the table of that schema and name in every catalog
            # the estate uses; one that names it describes that table only.
            estate = {t.lower() for e in self.result["edges"] for t in (e["src"], e["dst"])} | {w.table.lower() for w in self.result["writers"]} | set(known)
            for name, columns in self.table_classes.items():
                named = name.lower()
                for tid in ([named] if named.count(".") >= 2 else sorted(t for t in estate if t.count(".") >= 2 and sqlx.TableId.parse(t).in_catalog == named)):
                    known.setdefault(tid, {}).update(columns)
            self._known_classes = known
        return self._known_classes

    def staging_model(self, sname: str, db: str | None, schema: str, table: str) -> str:
        """Register a source table and return the name of its staging model.

        Only staging models read sources; everything else refers to the staging model.
        """
        s = self.sources.setdefault(sname, {"database": db, "schema": schema, "tables": set()})
        s["tables"].add(table)
        if (sname, table) not in self.staging:
            base = sqlx.short_name(f"stg_{sname}__{sqlx.snake(table)}")
            name, i = base, 2
            while name in self.staging.values():
                name, i = f"{base}_{i}", i + 1
            self.staging[(sname, table)] = name
        return self.staging[(sname, table)]

    @overload
    def conv(self, sql: str, cat: str, me: str, notes: list[str]) -> tuple[str, exp.Expr | str]: ...
    @overload
    def conv(self, sql: exp.Expr, cat: str, me: str, notes: list[str]) -> tuple[str, exp.Expr]: ...

    def conv(self, sql: exp.Expr | str, cat: str, me: str, notes: list[str]) -> tuple[str, exp.Expr | str]:
        """T-SQL (text or AST) -> target SQL with refs; records columns other models must provide."""
        tree: exp.Expr | str
        try:
            tree = sqlglot.parse_one(sql, read="tsql") if isinstance(sql, str) else sql
            for tname, cols in sqlx.columns_by_table(tree).items():
                w = self.by_table.get(sqlx.table_id(cat, tname))
                if w is not None and w.model != me:
                    self.required[w.model] |= cols
        except sqlx.SQL_ERRORS:
            tree = sql
        out, n, params = sqlx.to_dbt_sql(tree, lambda t: self.resolve(sqlx.table_id(cat, t), me), self.dialect, param_prefix=me)
        notes += n
        self.conv_failed = any(x.startswith(("could not parse", "could not transpile")) for x in n)
        for p in params:
            self.vars[p] = None
        return out, tree

    # ------------------------------------------------------------ data flows
    def build_flow(self, pkg: Package, task: Task, end_ref: str, end_out: str | None, me: str) -> FlowResult:
        """Return (ctes, last_cte, cols, notes, tests, rank, extras) for the chain ending at end_ref."""
        return Flow(self, pkg, task, me).result(end_ref, end_out)

    # ------------------------------------------------------------ models
    def run(self) -> Generator:
        for w in self.result["writers"]:
            pkg = self.pk[w.package]
            task = w.task_obj or next(t for t in pkg.tasks if t.name == w.task)
            m = Model(w.model, w.folder, w.package, w.task, w.table)
            if w.kind == "dataflow":
                # a writer of kind "dataflow" names a component of its task's data flow (assess): hence the casts in this branch
                up = cast(DataFlow, task.dataflow).upstream(cast(str, w.comp_ref))
                a, o = up[0] if up else (None, None)
                tests: list[tuple[str, DbtTest]]
                extras: Extras
                if a is None:
                    # nothing feeds this destination in the package: keep the model, so that readers of the table still resolve
                    dest = cast(DataFlow, task.dataflow).components[cast(str, w.comp_ref)]
                    expected = [(e, dt) for _p, e, dt in dest.col_map]
                    ctes = [("todo_no_input", self.placeholder(expected, f"destination '{dest.name}' has no input in the package"))]
                    notes = [f"destination '{dest.name}' has no input in the package: connect it to a source"]
                    last, cols, tests, rank, extras = "todo_no_input", [e for e, _dt in expected] or None, [], 2, {}
                else:
                    ctes, last, cols, notes, tests, rank, extras = self.build_flow(pkg, task, a, o, w.model)
                m.ctes, m.last, m.cols, m.notes, m.tests, m.rank, m.extras = ctes, last, cols, notes, tests, rank, extras
                if w.table.startswith("files.export."):
                    m.rank = max(m.rank, 1)
                    m.notes.append(f"SSIS wrote these rows to the file or blob destination '{cast(DataFlow, task.dataflow).components[cast(str, w.comp_ref)].name}': "
                                      "schedule the export from this model outside dbt")
                if "self_ref" in extras:
                    m.config = {"materialized": "incremental"}
                    m.rank = 2
                    m.notes.append(f"lookup '{extras['self_ref']}' reads this model's own table (insert only new rows): generated as an append-only "
                                      "incremental model; choose a unique_key and confirm the load semantics")
                dest = cast(DataFlow, task.dataflow).components[cast(str, w.comp_ref)]
                if dest.col_map and a is not None:
                    # the model exposes the old table's column names, in the destination's mapping order
                    to_table = {p: e for p, e, _dt in dest.col_map}
                    m.final_cols = [(p, e) for p, e, _dt in dest.col_map]
                    m.col_types = {e: dt for _p, e, dt in dest.col_map}
                    m.cols = [e for _p, e, _dt in dest.col_map]
                    m.tests = [(to_table.get(col, col), t) for col, t in tests if col in to_table or not dest.col_map]
                    if "scd" in extras:
                        extras["scd"] = {k: [to_table.get(c, c) for c in v] for k, v in extras["scd"].items()}
                if "scd" in extras and extras["scd"]["key"]:
                    m.key = extras["scd"]["key"]
                    self.snapshots.append((w.model, extras["scd"]))
            else:
                cat = catalog_of(pkg.connections.get(task.connection))
                self._sql_model(m, w, cat)
            self.models.append(m)
        # rejected-row exports become warn-level singular tests
        for pkg in self.pk.values():
            for t in pkg.running_tasks:
                if not t.dataflow:
                    continue
                for c in t.dataflow.components.values():
                    if c.kind == "file_destination" and is_reject_path(t.dataflow, c):
                        for a, o in t.dataflow.upstream(c.ref):
                            base = sqlx.short_name("assert_no_" + sqlx.snake(f"{t.name} {o}"))
                            name, i = base, 2
                            while name in {x[0] for x in self.tests}:  # two packages can share a task name
                                name, i = f"{base}_{i}", i + 1
                            ctes, last, _c, notes, _t, _r, _e = self.build_flow(pkg, t, a, o, name)
                            self.tests.append((name, pkg.name, t.name, c.name, ctes, last, notes))
        self._flag_shared_tables()
        self._flag_unclassified_leaves()
        self._break_cycles()
        self._flag_self_reads()
        self._fill_gaps()
        return self

    def _flag_shared_tables(self) -> None:
        """Several tasks loading one table became several models: say so, a person must combine them."""
        by_table: defaultdict[str, list[Model]] = defaultdict(list)
        for m in self.models:
            by_table[m.table].append(m)
        for table, ms in by_table.items():
            if len(ms) > 1:
                names = ", ".join(x.name for x in ms)
                for m in ms:
                    m.notes.append(f"{table} is loaded by {len(ms)} tasks, which became models {names}: combine them into one model")
                    m.rank = max(m.rank, 1)

    def _flag_unclassified_leaves(self) -> None:
        """A table that nothing else reads and that is not named as a dimension or fact may be a mart: a person decides."""
        body = "\n".join(sql for m in self.models for _n, sql in m.ctes)
        for m in self.models:
            if m.folder == "intermediate" and "{{ ref('%s') }}" % m.name not in body:
                m.notes.append("no other model reads this one and its table is not named as a dimension or fact: "
                                  "if it is consumed directly, rename it dim_* or fct_* and move it to marts")

    def _break_cycles(self) -> None:
        """dbt cannot build models that depend on each other. SSIS can: a package may read a table,
        stage changes and write the same table back. Inside such a cycle each model reads the other
        tables as they were before the load (a source), and is marked for manual work."""
        refs = {m.name: set(re.findall(r"\{\{ ref\('([^']+)'\) \}\}", "\n".join(sql for _n, sql in m.ctes))) for m in self.models}
        by_name = {m.name: m for m in self.models}

        def reaches(start: str, goal: str, seen: set[str]) -> bool:
            for nxt in refs.get(start, ()):
                if nxt == goal or (nxt not in seen and not seen.add(nxt) and reaches(nxt, goal, seen)):  # type: ignore[func-returns-value]  # add() gives None: "not" makes it a step that is always taken
                    return True
            return False

        in_cycle = {n for n in refs if reaches(n, n, set())}
        for name in sorted(in_cycle):
            m, cut = by_name[name], []
            for other in sorted(refs[name] & in_cycle):
                cat, schema, table = sqlx.TableId.parse(by_name[other].table)
                jinja = "{{ ref('%s') }}" % self.staging_model(f"{sqlx.snake(cat)}_{sqlx.snake(schema)}", cat, schema, table)
                m.ctes = [(n, sql.replace("{{ ref('%s') }}" % other, jinja)) for n, sql in m.ctes]
                cut.append(other)
            if cut:
                m.rank = 2
                m.notes.append(f"circular dependency with {', '.join(cut)} in the SSIS load: this model reads those tables as they were "
                                  "before the load (as sources); decide the real order or merge the models")

    def _flag_self_reads(self) -> None:
        for m in self.models:
            body = "\n".join(sql for _n, sql in m.ctes)
            if "{{ this }}" in body and "is_incremental()" not in body and m.config.get("materialized") != "incremental":
                m.rank = 2
                m.notes.append("reads its own table outside an incremental model: the build fails until the table exists; make the model incremental")

    def _sql_model(self, m: Model, w: Writer, cat: str) -> None:
        s = cast(exp.Expr, w.stmt)  # a writer made from a SQL statement carries the statement (assess)
        notes: list[str]
        key: list[str]
        manual: list[str]
        notes, key, manual = [], [], []
        if w.kind == "merge":
            sel, key = self._merge_select(s, notes, manual)
            m.config = {"materialized": "incremental", "unique_key": key or None}
        elif w.kind == "select_into":
            sel = s.copy()
            sel.set("into", None)
            notes.append("SELECT ... INTO became a full-rebuild table: the original statement created the table each time it ran")
        else:
            sel = s.expression.copy()
            if s.args.get("with_") is not None and sel.args.get("with_") is None:
                sel.set("with_", s.args["with_"].copy())  # the CTEs written in front of the INSERT belong to its query
            tcols = [c.name for c in s.this.expressions] if isinstance(s.this, exp.Schema) else []
            first = cast(exp.Select, sel if isinstance(sel, exp.Select) else sel.find(exp.Select))  # found: the query of an INSERT ... SELECT is a SELECT or a UNION of them (sqlx.classify)
            if tcols and len(tcols) == len(first.expressions):
                first.set("expressions", [exp.alias_(e.unalias(), c) for e, c in zip(first.expressions, tcols, strict=True)])
            elif not tcols:
                notes.append("the INSERT names no columns and fills the table by position: the model has the query's column names; "
                             "check them against the table")
            # insert-only-new-keys pattern: NOT EXISTS (select .. from <target> where target.k = src.k)
            where = first.args.get("where")
            tgt_name = sqlx.TableId.parse(w.table).in_catalog
            if where is not None:
                parts = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
                keep = []
                for p in parts:
                    ex = p.this if isinstance(p, exp.Not) and isinstance(p.this, exp.Exists) else None
                    sub_t = ex.this.find(exp.Table) if ex is not None else None
                    found = self._new_key_columns(cast(exp.Exists, ex).this, sub_t) if sub_t is not None and f"{sub_t.db or 'dbo'}.{sub_t.name}" == tgt_name else None
                    if found:
                        key += found
                    else:  # not the pattern, or a narrower rule ("no current row for this key"): the condition stays
                        keep.append(p)
                if key:
                    first.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
                    m.config = {"materialized": "incremental", "unique_key": key}
                    notes.append(f"'insert only new keys' (NOT EXISTS against the target) became an incremental model keyed on {', '.join(key)}; "
                                 "note that dbt will also update existing keys unless merge_update_columns is restricted")
            if not key:
                notes.append("INSERT ... SELECT became a full-rebuild table; confirm the original was not appending history")
        for table in sel.find_all(exp.Table):
            if sqlx._is_temp(table):
                manual.append(f"reads temporary table #{table.name}, which another statement of the task fills: fold that statement into this model")
            elif not table.name:  # a table-valued function: its body is not in the package
                manual.append(f"reads the result of function {' '.join(table.this.sql('tsql').split())[:60]}, which is not in the package: replace it with a model")
        sql, tree = self.conv(sel, cat, w.model, notes)
        if self.conv_failed:
            manual.append("the statement could not be converted: the SQL below is the original")
        # What the select says about a column, then what is known about the table it loads: the old side of
        # a reconciliation reads that table, so its own column types decide how a column is compared.
        col_types = reconcile.infer_select_classes(sel, cat, self.known_classes())
        of_target = self.known_classes().get(w.table.lower(), {})
        col_types.update({c: of_target[c.lower()] for c in (sqlx.select_columns(tree) or []) if c.lower() in of_target})
        m.col_types = col_types
        if len(key) == 1:
            m.tests += [(key[0], "unique"), (key[0], "not_null")]
        notes += list(dict.fromkeys(manual))
        m.ctes, m.last, m.cols, m.notes, m.rank, m.key = [("final", sql)], "final", sqlx.select_columns(tree), notes, 2 if manual else 1, key

    @staticmethod
    def _new_key_columns(subquery: exp.Expr, target: exp.Table) -> list[str] | None:
        """Columns of the target that a NOT EXISTS subquery compares with the incoming row, when that is all it does.

        Returns None when the subquery has any other condition: then it is not "this key is not in
        the table yet" but a narrower rule, which must stay in the query.
        """
        where = subquery.args.get("where")
        if where is None:
            return None
        alias, columns = target.alias or target.name, []
        for condition in (list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]):
            sides = (condition.left, condition.right) if isinstance(condition, exp.EQ) else ()
            if len(sides) != 2 or not all(isinstance(side, exp.Column) for side in sides):
                return None
            mine = [side for side in sides if cast(exp.Column, side).table == alias]  # Columns: tested in the line above
            if len(mine) != 1:
                return None
            columns.append(mine[0].name)
        return columns

    def _merge_select(self, s: exp.Expr, notes: list[str], manual: list[str]) -> tuple[exp.Expr, list[str]]:
        """(select for the model, key columns) of a MERGE.

        The model is built from the INSERT branch: its expressions over the USING source, named as
        the target columns. Whatever else the statement does (an UPDATE that sets other values, a
        condition on a branch, a DELETE of rows missing from the source) is listed, and makes the
        model manual work when it changes which rows or values the table ends up with.
        """
        using = s.args["using"]
        target, source = s.this.alias_or_name, using.alias_or_name
        key = list(dict.fromkeys(side.name for eq in s.args["on"].find_all(exp.EQ) for side in (eq.left, eq.right)
                                 if isinstance(side, exp.Column) and side.table == target))
        whens = list(s.args["whens"].expressions) if s.args.get("whens") is not None else []
        insert = next((w.args["then"] for w in whens if isinstance(w.args.get("then"), exp.Insert) and not w.args.get("matched")), None)
        columns = [c.name for c in insert.this.expressions] if insert is not None and insert.this is not None else []
        values = list(insert.expression.expressions) if insert is not None and insert.expression is not None else []
        if columns and len(columns) == len(values):
            inner = using.this if isinstance(using, exp.Subquery) and isinstance(using.this, exp.Select) else None
            made = {e.alias_or_name.lower(): e for e in inner.expressions} if inner is not None and not any(e.is_star for e in inner.expressions) else {}
            if made and all(isinstance(value, exp.Column) and value.table == source and value.name.lower() in made for value in values):
                # every inserted value is a column of the USING query as it is: the model is that query under the target's names
                sel = cast(exp.Select, inner).copy()  # a Select: without one, made is empty
                sel.set("expressions", [exp.alias_(made[value.name.lower()].unalias().copy(), column) for value, column in zip(values, columns, strict=True)])
            else:
                source_table = using.copy()
                if not source_table.alias:
                    source_table.set("alias", exp.TableAlias(this=exp.to_identifier(source)))
                sel = exp.select(*[exp.alias_(value.copy(), column) for value, column in zip(values, columns, strict=True)]).from_(source_table)
            inserted = {column.lower(): value.sql("tsql") for column, value in zip(columns, values, strict=True)}
        else:
            sel = using.this.copy() if isinstance(using, exp.Subquery) else exp.select("*").from_(using.copy())
            inserted = None
            manual.append("the MERGE has no INSERT branch with a column list: the model is its USING query as written; write the select by hand")
        notes.append("MERGE became an incremental model keyed on " + (", ".join(key) or "?") + "; the source query is not yet filtered to changed rows")
        for when in whens:
            then, condition = when.args.get("then"), when.args.get("condition")
            if isinstance(then, exp.Update):
                different = [eq.this.name for eq in then.expressions if isinstance(eq, exp.EQ)
                             and inserted is not None and inserted.get(eq.this.name.lower()) != eq.expression.sql("tsql")]
                updated = {eq.this.name.lower() for eq in then.expressions if isinstance(eq, exp.EQ)} | {k.lower() for k in key}
                never = [column for column in columns if inserted is not None and column.lower() not in updated]
                if different:
                    manual.append(f"the UPDATE branch sets {', '.join(different)} to something else than the INSERT branch does: the model uses the INSERT values")
                if never:
                    notes.append(f"the UPDATE branch leaves {', '.join(never)} as first inserted; the model overwrites them on every run unless merge_update_columns is set")
            elif not isinstance(then, exp.Insert):  # DELETE
                manual.append("the MERGE deletes rows" + (" that are missing from the source" if when.args.get("source") else "")
                              + ": an incremental model does not delete; decide how removed rows leave the table")
            if condition is not None:
                manual.append(f"a branch only applies when {' '.join(condition.sql('tsql').split())[:80]}: the model applies it to every row")
        missing = [k for k in key if inserted is not None and k.lower() not in inserted]
        if missing:
            manual.append(f"the join key {', '.join(missing)} is not among the inserted columns, so the model has no such column: choose the unique_key by hand")
        return sel, key

    def _fill_gaps(self) -> None:
        """Columns that other models read from this model but its flow never produces
        (typically identity keys and SCD flags created by the old table DDL)."""
        for m in self.models:
            m.gap_cols = []
            need, have = self.required.get(m.name, set()), m.cols
            if not need or have is None:
                continue
            missing = sorted(c for c in need if c.lower() not in {h.lower() for h in have})
            key = m.key
            for c in missing:
                if re.search(r"(key|_sk|_id)$", c, flags=re.I) and key:
                    # The key columns are quoted while the expression is built, then written as the target needs them:
                    # a key called "Customer No" or "Order" must not break the expression.
                    cast = " || '|' || ".join(f"cast({exp.to_identifier(k, quoted=True).sql('postgres')} as text)" for k in key)
                    tree = sqlglot.parse_one(f"md5({cast})", read="postgres")
                    for identifier in tree.find_all(exp.Identifier):
                        identifier.set("quoted", not sqlx.is_plain_identifier(identifier.this, self.dialect))
                    m.gap_cols.append(f"{tree.sql(dialect=self.dialect)} as {self.q(c)}")
                    m.notes.append(f"column {c} is read by other models but never produced by the SSIS flow (identity column in the old table?): generated as a hash of {', '.join(key)}; old integer keys will not match")
                elif re.search(r"^is_?current$", c, flags=re.I) and "scd" in m.extras:
                    m.gap_cols.append(f"1 as {self.q(c)}")
                    m.notes.append(f"column {c} is read by other models: set to 1 because this model holds current rows only")
                else:
                    m.notes.append(f"column {c} is read by other models but not produced here: add it by hand")
                    m.rank = 2
                m.rank = max(m.rank, 1)

    # ------------------------------------------------------------ writing
    def render_model(self, m: Model) -> str:
        """The text of one model file."""
        cfg = ", ".join(f"{k}={v!r}" for k, v in m.config.items() if v)
        head = [f"-- Generated by etl-modernizer from SSIS package {m.package}, task \"{m.task}\".",
                f"-- Replaces the load of {m.table}.", f"-- Status: {STATUS[m.rank]}"]
        head += [f"-- TODO {n}" for n in m.notes]
        head = [safetext.comment(line) for line in head]  # names and notes hold text from the package
        body = "with " + ",\n\n".join(f"{n} as (\n{ind(sql)}\n)" for n, sql in m.ctes)
        if m.final_cols:
            sel = [self.q(p) if p == e else f"{self.q(p)} as {self.q(e)}" for p, e in m.final_cols]
            final = "select\n" + ind(",\n".join(sel + m.gap_cols))
        else:
            final = "select *" if not m.gap_cols else "select\n    *,\n" + ind(",\n".join(m.gap_cols))
        return "{{ config(" + cfg + ") }}\n\n" + "\n".join(head) + "\n\n" + safetext.body(body + f"\n\n{final}\nfrom {m.last}\n")

    def render_notes(self) -> str:
        """The text of MIGRATION_NOTES.md."""
        lines = ["# Migration notes", "", f"Target dialect: `{self.dialect}`. Every model is a draft: read the status and TODOs before trusting it.", ""]
        for m in sorted(self.models, key=lambda x: -x.rank):
            lines += [f"## {m.name} ({STATUS[m.rank]})", "", safetext.one_line(f"From `{m.package}` / `{m.task}`, replaces `{m.table}`."), ""]
            lines += [f"- {safetext.one_line(n)}" for n in m.notes] or ["- no open points"]
            lines.append("")
        if self.vars:
            lines += ["## dbt vars to set", "", "SSIS parameters became these vars. Each defaults to null until it is set (`--vars` or `dbt_project.yml`).", ""]
            lines += [f"- `{v}`" for v in sorted(self.vars)] + [""]
        outside = [i for i in self.result["items"] if i["mode"] in ("manual", "ingest", "orchestration") and not i["kind"].startswith(("script_component", "oledb"))]
        lines += ["## Work that does not become a dbt model", ""]
        lines += [safetext.one_line(f"- `{i['package']}` / `{i['task']}`: {i['note']}") for i in outside]
        return "\n".join(lines) + "\n"

    def render(self) -> dict[str, str]:
        """Every file of the generated project: {path relative to the project, with forward slashes: text}."""
        def yaml_dump(data: Yaml) -> str:
            # The generator writes no Jinja into YAML, so every delimiter in it is text from a package.
            return safetext.literal(yaml.safe_dump(data, sort_keys=False, width=120, allow_unicode=True))

        files = {"dbt_project.yml": yaml_dump({
            "name": "modernized", "version": "0.1.0", "config-version": 2, "profile": "modernized",
            "model-paths": ["models"], "snapshot-paths": ["snapshots"], "test-paths": ["tests"],
            "flags": {"send_anonymous_usage_stats": False},
            # vars are not declared here: every use has the default 'null', so the project compiles before they are set
            "vars": {},
            "models": {"modernized": {"staging": {"+materialized": "view"}, "intermediate": {"+materialized": "table"}, "marts": {"+materialized": "table"}}},
        })}
        srcs = []
        for name, s in sorted(self.sources.items()):
            d: Yaml = {"name": name}
            if s["database"]:
                d["database"] = s["database"]
            d["schema"] = s["schema"]
            d["tables"] = [{"name": t} for t in sorted(s["tables"])]
            srcs.append(d)
        files["models/staging/_sources.yml"] = yaml_dump({"version": 2, "sources": srcs})
        by_folder: defaultdict[str, list[Yaml]] = defaultdict(list)
        # one thin staging model per source table: the only place a source is read
        for (sname, table), name in sorted(self.staging.items(), key=lambda kv: kv[1]):
            where = ".".join(x for x in (self.sources[sname]["database"], self.sources[sname]["schema"], table) if x)
            files[f"models/staging/{sname}/{name}.sql"] = (
                safetext.comment(f"-- Generated by etl-modernizer: staging model of source table {where}.") + "\n"
                "-- Rename and type its columns here. Joins, filters and business rules belong in intermediate models.\n\n"
                f"select *\nfrom {{{{ source({safetext.jinja_string(sname)}, {safetext.jinja_string(table)}) }}}}\n")
            by_folder[f"staging/{sname}"].append({"name": name, "description": f"Staging model of source table {where}: one row per source row, no logic."})
        for m in self.models:
            files[f"models/{m.folder}/{m.name}.sql"] = self.render_model(m)
            cols: defaultdict[str, list[DbtTest]] = defaultdict(list)
            for col, t in m.tests:
                if t not in cols[col]:
                    cols[col].append(t)
            entry: Yaml = {"name": m.name, "description": f"Draft converted from SSIS package {m.package}, task '{m.task}'. Conversion status: {STATUS[m.rank]}."}
            if cols:
                entry["columns"] = [{"name": c, "data_tests": ts} for c, ts in cols.items()]
            by_folder[m.folder].append(entry)
        for folder, entries in by_folder.items():
            files[f"models/{folder}/_models.yml"] = yaml_dump({"version": 2, "models": entries})
        for model, scd in self.snapshots:
            check = scd["type2"] or "all"
            files[f"snapshots/{model}_snapshot.sql"] = (
                f"{{% snapshot {model}_snapshot %}}\n{{{{ config(target_schema='snapshots', unique_key={(scd['key'][0] if len(scd['key']) == 1 else scd['key'])!r}, strategy='check', check_cols={check!r}) }}}}\n\n"
                + safetext.comment(f"-- Type 2 history for {model}. SSIS tracked history on: {', '.join(scd['type2']) or 'n/a'}; overwrote: {', '.join(scd['type1']) or 'n/a'}.") + "\n"
                f"select * from {{{{ ref('{model}') }}}}\n\n{{% endsnapshot %}}\n")
        for name, pkg, task, comp, ctes, last, notes in self.tests:
            body = "with " + ",\n\n".join(f"{n} as (\n{ind(sql)}\n)" for n, sql in ctes)
            files[f"tests/{name}.sql"] = (
                "{{ config(severity='warn') }}\n\n"
                + safetext.comment(f"-- SSIS package {pkg}, task \"{task}\" wrote these rows to the file destination '{comp}'.") + "\n"
                "-- In dbt they surface as a warning instead of a file nobody reads.\n"
                + "".join(safetext.comment(f"-- TODO {note}") + "\n" for note in notes) + "\n" + safetext.body(body + f"\n\nselect *\nfrom {last}\n"))
        files["MIGRATION_NOTES.md"] = self.render_notes()
        return files

    def write(self, out: str | Path) -> Path:
        """Write the generated project to a folder. All text comes from render()."""
        out = Path(out)
        (out / "models").mkdir(parents=True, exist_ok=True)
        for path, text in self.render().items():
            target = out / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return out

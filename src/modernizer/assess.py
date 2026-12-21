"""Inventory, complexity scoring, effort estimate, lineage and migration waves."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TypedDict

from . import procs, sqlx
from .dtsx import Package

# kind -> (complexity points, conversion mode, note)
# modes: auto = generated and expected to work; review = generated, a person must check the logic;
#        manual = cannot be generated; ingest = belongs in an ingestion tool, not dbt;
#        orchestration = belongs in the scheduler; dropped = not needed in dbt at all.
WEIGHTS = {
    "source_table": (1, "auto", ""),
    "source_query": (2, "auto", ""),
    "file_source": (2, "ingest", "file must be landed in a table by an ingestion step"),
    "destination": (1, "auto", ""),
    "file_destination": (1, "review", "reject file: becomes a warn-level test"),
    "file_export": (2, "review", "rows exported to a file or blob: the model is generated; schedule the export itself outside dbt"),
    "lookup": (2, "auto", "becomes a join chosen from the package's no-match setting, plus a relationships test where rows must match"),
    "derived": (1.5, "review", "expressions translated; check each one"),
    "split": (2, "review", "becomes a where clause; rejected rows should become a test"),
    "aggregate": (2, "auto", ""),
    "sort": (0.5, "dropped", "ordering is not needed in a warehouse model"),
    "sort_distinct": (2, "review", "sort that removes rows with duplicate sort values: becomes one row per key; which row is kept is not defined, as in SSIS"),
    "destination_unnamed": (3, "manual", "destination names no table (it writes through a SQL command or a variable): no model is generated for it"),
    "dangling_path": (1, "manual", "a path of the data flow names a component or an output that is not in the package: the flow is incomplete"),
    "disabled": (0, "dropped", "disabled in the package: it does not run, so nothing is generated for it; enable or delete it before the migration"),
    "union": (1, "auto", ""),
    "merge_join": (3, "review", "join keys come from upstream sort order; confirm them"),
    "multicast": (0.5, "dropped", "a dbt model can be referenced many times"),
    "convert": (1, "auto", ""),
    "rowcount": (0.5, "dropped", "replace with a row-count test or run metadata"),
    "scd": (4, "review", "becomes a dbt snapshot; confirm key and tracked columns"),
    "oledb_command": (5, "manual", "row-by-row SQL: redesign as a set-based model"),
    "script_component": (8, "manual", "custom C#/VB code: port the logic by hand"),
    "unknown": (4, "manual", "component type not recognised"),
    # ---- found in real packages
    "source_proc": (6, "manual", "source is a stored procedure call: its body is not in the package and must be assessed separately"),
    "source_unparsed": (3, "manual", "source SQL could not be parsed"),
    "source_dynamic": (4, "manual", "table or query is supplied by a variable at run time"),
    "lookup_cache": (3, "manual", "lookup against a cache connection: point it at the model that replaces the cached query"),
    "cache_transform": (1, "review", "fills a lookup cache: becomes the model or CTE that the lookup joins to"),
    "fuzzy_lookup": (8, "manual", "fuzzy matching has no dbt equivalent: redesign with exact keys, a matching service or a UDF"),
    "sampling": (1, "review", "row sampling: decide whether the sample is still needed"),
    "term_extraction": (8, "manual", "text mining component: no dbt equivalent"),
    "term_lookup": (8, "manual", "text mining component: no dbt equivalent"),
    "data_mining_query": (8, "manual", "Analysis Services data mining query: no dbt equivalent"),
    "custom_component": (8, "manual", "third-party or in-house pipeline component: its logic is not in the package"),
    "sql_truncate": (0.5, "dropped", "dbt materialisations rebuild the table"),
    "sql_delete": (1, "review", "check whether this is a reload window or a business rule"),
    "sql_insert_select": (3, "review", "becomes a model; check load semantics (append vs rebuild)"),
    "sql_merge": (4, "review", "becomes an incremental model with a unique key"),
    "sql_update": (3, "manual", "in-place update: fold the rule into the model that builds the table"),
    "sql_exec_proc": (6, "manual", "stored procedure: its body is not in the package and must be assessed separately"),
    "sql_select": (1, "review", "result probably feeds a variable; check usage"),
    "sql_select_into": (3, "review", "becomes a model; SELECT ... INTO creates the table on every run, so the model is a full rebuild"),
    "sql_insert_exec": (6, "manual", "loads a table from the result of a stored procedure: the procedure must be assessed and ported"),
    "sql_other": (2, "manual", "statement type not recognised"),
    "sql_unparsed": (3, "manual", "SQL could not be parsed"),
    "script_task": (8, "manual", "custom C#/VB code: port to Python or an orchestrator task"),
    "execute_package": (0.5, "orchestration", "replaced by the dbt DAG and the scheduler"),
    "foreach": (3, "orchestration", "loop over files or values: move to ingestion or the scheduler"),
    "forloop": (3, "orchestration", "loop: move to the scheduler"),
    "sequence": (0, "dropped", ""),
    "send_mail": (0.5, "orchestration", "use scheduler alerting"),
    "ftp": (2, "ingest", "file transfer: move to an ingestion or scheduler task"),
    "file_system": (1, "orchestration", "file housekeeping: move to the scheduler"),
    "other": (3, "manual", "task type not recognised"),
    # ---- found in real packages
    "proc_dml": (6, "manual", "stored procedure with data changes or procedural logic: rewrite it as models"),
    "proc_query": (2, "review", "stored procedure that only returns rows: its SELECT can replace the call"),
    "proc_repeat": (0.5, "review", "another call of a procedure that is already counted"),
    "sql_empty": (3, "manual", "SQL statement is empty or supplied at run time (variable, file or expression)"),
    "expression_task": (0.5, "orchestration", "sets a variable: replace with scheduler parameters or dbt vars"),
    "execute_process": (3, "manual", "runs an external program: move the call to the scheduler and assess what the program does"),
    "data_profiling": (1, "review", "data profiling: replace with dbt tests or a profiling tool"),
    "custom_task": (6, "manual", "third-party or in-house task: its logic is not in the package"),
    "constraint_expression": (0.5, "orchestration", "conditional precedence constraint: reproduce the condition in the scheduler"),
    "unreadable_package": (8, "manual", "package file could not be read; assess it by hand"),
}

DEFAULT_EFFORT = {
    "hours_per_point": {"auto": 0.4, "review": 0.9, "manual": 2.5, "ingest": 1.5, "orchestration": 1.0, "dropped": 0.1},
    "hours_per_package_fixed": 3.0,
    "project_overhead_pct": 25,
    "range_pct": 30,
    "manual_baseline_hours_per_point": 2.5,
    "hours_per_day": 8,
}


@dataclass
class Writer:
    """Something in the estate that produces a table, i.e. a future dbt model."""
    package: str
    task: str
    kind: str  # dataflow | insert_select | select_into | merge
    table: str  # catalog.schema.table
    model: str = ""
    folder: str = ""
    comp_ref: str | None = None
    stmt: object = None
    task_obj: object = None
    sources: list = field(default_factory=list)


def catalog_of(conn):
    if conn is None:
        return "unknown"
    m = re.search(r"(?:Initial Catalog|Database)\s*=\s*([^;]+)", conn.connection_string, flags=re.I)
    return m.group(1).strip() if m else conn.name


def comp_tables(pkg, comp):
    """Tables a component reads (sources, lookups) as catalog.schema.table ids."""
    cat = catalog_of(pkg.connections.get(comp.connection))
    if comp.kind == "file_source":
        return [f"files.landing.{sqlx.snake(comp.connection or comp.name)}"]
    if comp.reads_cache:
        return []  # reads a cache connection, not a table
    if comp.query and comp.kind in ("source", "lookup"):
        return [sqlx.table_id(cat, t) for t in sqlx.source_tables(comp.query)]
    if comp.table_name and comp.kind in ("source", "lookup"):
        return [sqlx.table_id(cat, sqlx.written_name(comp.table_name))]
    return []


def dest_table(pkg, comp):
    cat = catalog_of(pkg.connections.get(comp.connection))
    return sqlx.table_id(cat, sqlx.written_name(comp.table_name)) if comp.table_name else None


# whole words only: "Write badges" and "ErrorLog extract" are exports, "Rejects" and "Error rows" are not
REJECT_WORDS = re.compile(r"\b(?:reject(?:s|ed|ions?)?|invalid|quarantined?|unmatched|no[ _]?match|errors|error[ _](?:rows?|output|file))\b", re.I)


def is_reject_path(df, comp):
    """Is this file destination a reject file rather than an export?

    Yes when its own name, its connection or the output that feeds it says so,
    or when it is fed by a lookup's no-match output. Everything else is an export.
    """
    words = lambda text: re.sub(r"[_\W]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or ""))
    if REJECT_WORDS.search(words(f"{comp.name} {comp.connection or ''}")):
        return True
    for a, o in df.upstream(comp.ref):
        if REJECT_WORDS.search(words(o)) or (df.components[a].kind == "lookup" and "no match" in (o or "").lower()):
            return True
    return False


def upstream_components(df, ref, seen=None):
    seen = seen if seen is not None else []
    for a, _o in df.upstream(ref):
        if a not in seen:
            seen.append(a)
            upstream_components(df, a, seen)
    return seen


class Item(TypedDict):
    """One scored thing in a package: a task or a data flow component. Written to assessment.json as it is."""
    package: str
    task: str
    item: str  # name of the task or component
    kind: str  # a key of WEIGHTS
    mode: str  # auto | review | manual | ingest | orchestration | dropped
    points: float  # complexity points
    note: str  # why it has that mode, and what was found in it


def _item(pkg, task, name, key, extra="") -> Item:
    pts, mode, note = WEIGHTS[key]
    return {"package": pkg, "task": task, "item": name, "kind": key, "mode": mode, "points": pts,
            "note": "; ".join(x for x in (note, extra) if x)}


def component_key(c):
    """Scoring key of a data flow component. Shared with the generator so both agree."""
    if c.kind == "source":
        if c.dynamic and not (c.query or c.table_name):
            return "source_dynamic"
        if c.query:
            return {"proc": "source_proc", "unparsed": "source_unparsed"}.get(sqlx.source_kind(c.query), "source_query")
        return "source_table"
    if c.reads_cache:
        return "lookup_cache"
    if c.removes_duplicates:
        return "sort_distinct"
    if c.kind == "destination" and not c.table_name:
        return "destination_unnamed"
    return c.kind if c.kind in WEIGHTS else "unknown"


def _task_extra(t):
    """Notes that apply to any task: where it runs and what is only known at run time."""
    extra = []
    if t.event:
        extra.append(f"runs in the {t.event} event handler" + (f" of '{t.container}'" if t.container else ""))
    if t.prop_expressions:
        extra.append("set by expression at run time: " + ", ".join(sorted(t.prop_expressions)))
    return extra


def model_name(table, taken):
    """Name and folder of the model that replaces a table, following the staging / intermediate / marts convention.

    Tables named as dimensions or facts become dim_* / fct_* in marts. Every
    other table the estate loads, including the old staging tables, becomes an
    int_* model: staging in dbt is reserved for one thin model per source table,
    which the generator writes separately.
    """
    cat, schema, name = sqlx.TableId.parse(table)
    n = sqlx.snake(name)
    n = re.sub(r"^fact_", "fct_", n)
    if n.startswith(("dim_", "fct_")):
        folder = "marts"
    else:
        n = re.sub(r"^(stg|int)_", "", n)
        n, folder = ("int_export_" if cat == "files" else "int_") + n, "intermediate"
    base, i = sqlx.short_name(n), 2
    n = base
    while n in taken:
        n, i = f"{base}_{i}", i + 1
    taken.add(n)
    return n, folder


def _size_procedure_calls(items, calls, procedures):
    """Replace the flat score of a procedure call by one taken from the procedure's source, when it is known."""
    seen = set()
    for it, sql in calls:
        proc = procedures.get(procs.called_procedure(sql) or "")
        if proc is None:
            continue
        if proc.name in seen:
            key, pts, extra = "proc_repeat", WEIGHTS["proc_repeat"][0], f"{proc.name}, counted at its first call"
        else:
            seen.add(proc.name)
            key = "proc_dml" if proc.changes_data else "proc_query"
            pts, extra = proc.points, f"{proc.name} sized from {proc.path}: {proc.summary}"
        it.update(kind=key, mode=WEIGHTS[key][1], points=pts, note=f"{WEIGHTS[key][2]}; {extra}")


def assess(packages: list[Package], effort=None, procedures=None):
    effort = {**DEFAULT_EFFORT, **(effort or {})}
    effort["hours_per_point"] = {**DEFAULT_EFFORT["hours_per_point"], **effort.get("hours_per_point", {})}
    items, writers, edges, reads = [], [], [], defaultdict(set)
    proc_calls = []  # (item, SQL of the call)
    taken = set()
    for pkg in packages:
        for t in pkg.tasks:
            if t.disabled:  # it does not run: listed with the reason, not converted
                inside = f"{len(t.dataflow.components)} components" if t.dataflow else t.kind.replace("_", " ")
                items.append(_item(pkg.name, t.name, t.name, "disabled", inside))
                continue
            if t.kind == "dataflow" and t.dataflow:
                df = t.dataflow
                if t.prop_expressions:  # for example "[Lookup].[SqlCommand]": the query is built at run time
                    dyn = any(k.endswith(("[SqlCommand]", "[OpenRowset]")) for k in t.prop_expressions)
                    items.append(_item(pkg.name, t.name, t.name, "source_dynamic" if dyn else "expression_task",
                                       "set by expression at run time: " + ", ".join(sorted(t.prop_expressions))))
                for start, end in df.dangling:
                    items.append(_item(pkg.name, t.name, " ".join(f"{start} -> {end}".split())[:70], "dangling_path"))
                for c in df.components.values():
                    key = component_key(c)
                    if c.kind == "file_destination" and not is_reject_path(df, c):
                        key = "file_export"
                    extra = [f"runs in the {t.event} event handler"] if t.event else []
                    if c.kind == "script_component":
                        if c.script_lines:
                            extra.append(f"{c.script_lines} lines of code")
                    if c.kind in ("unknown", "custom_component"):
                        extra.append(c.user_type or c.class_id)
                    if c.dynamic:
                        extra.append(c.dynamic)
                    replaced = [made.column for made in c.derivations if made.replaces] if c.kind == "derived" else []
                    if replaced:
                        extra.append(f"replaces column(s) in place: {', '.join(replaced)}")
                    it = _item(pkg.name, t.name, c.name, key, "; ".join(extra))
                    if replaced:
                        it["points"] += 0.5 * len(replaced)
                    if key == "source_proc":
                        proc_calls.append((it, c.query))
                    if c.kind == "derived":
                        n = sum(1 for o in c.outputs for _c in o.columns)
                        it["points"] += 0.5 * max(0, n - 1)
                    items.append(it)
                for c in df.components.values():
                    if c.kind not in ("destination", "file_destination"):
                        continue
                    ups = [df.components[r] for r in upstream_components(df, c.ref)]
                    srcs = sorted({tb for u in ups for tb in comp_tables(pkg, u)})
                    for tb in srcs:
                        reads[pkg.name].add(tb)
                    if c.kind == "destination" and dest_table(pkg, c):
                        tbl = dest_table(pkg, c)
                        w = Writer(pkg.name, t.name, "dataflow", tbl, comp_ref=c.ref, sources=srcs, task_obj=t)
                        w.model, w.folder = model_name(tbl, taken)
                        writers.append(w)
                        edges += [{"src": s, "dst": tbl, "package": pkg.name, "via": t.name} for s in srcs]
                    elif c.kind == "file_destination":
                        dst = f"files.export.{sqlx.snake(c.connection or c.name)}"
                        edges += [{"src": s, "dst": dst, "package": pkg.name, "via": t.name} for s in srcs]
                        if not is_reject_path(df, c):  # a real export: the rows it wrote become a model
                            w = Writer(pkg.name, t.name, "dataflow", dst, comp_ref=c.ref, sources=srcs, task_obj=t)
                            w.model, w.folder = model_name(dst, taken)
                            writers.append(w)
            elif t.kind == "sql":
                cat = catalog_of(pkg.connections.get(t.connection))
                notes = "; ".join(_task_extra(t))
                dynamic = t.sql_source != "DirectInput" or any("SqlStatementSource" in k for k in t.prop_expressions)
                statements = [] if dynamic else sqlx.classify(t.sql or "")
                if not statements:  # nothing to analyse: score it, never skip it
                    why = f"statement source is {t.sql_source}" if t.sql_source != "DirectInput" else ""
                    items.append(_item(pkg.name, t.name, t.name, "sql_empty", "; ".join(x for x in (why, notes) if x)))
                for kind, tgt, srcs, ast, raw in statements:
                    first = " ".join(raw.split())[:70]
                    items.append(_item(pkg.name, t.name, first, f"sql_{kind}", notes))
                    if kind == "exec_proc":
                        proc_calls.append((items[-1], raw))
                    elif kind == "insert_exec":  # size the procedure it calls, like any other call
                        proc_calls.append((items[-1], f"exec {sqlx.insert_exec(raw)[2]}"))
                    full = [sqlx.table_id(cat, s) for s in srcs]
                    for s in full:
                        reads[pkg.name].add(s)
                    if kind in ("insert_select", "select_into", "merge") and tgt:
                        tbl = sqlx.table_id(cat, tgt)
                        w = Writer(pkg.name, t.name, kind, tbl, stmt=ast, sources=full, task_obj=t)
                        w.model, w.folder = model_name(tbl, taken)
                        writers.append(w)
                        edges += [{"src": s, "dst": tbl, "package": pkg.name, "via": t.name} for s in full if s != tbl]
                    elif kind == "update" and tgt:
                        edges += [{"src": s, "dst": sqlx.table_id(cat, tgt), "package": pkg.name, "via": t.name} for s in full]
            else:
                extra = _task_extra(t)
                if t.kind == "script_task" and t.script_lines:
                    extra.append(f"{t.script_lines} lines of code")
                if t.kind == "execute_package":
                    extra.append(f"runs {t.child_package}")
                if t.kind in ("other", "custom_task"):
                    extra.append(t.exec_type.split(",")[0])
                if t.note:
                    extra.append(t.note)
                items.append(_item(pkg.name, t.name, t.name, t.kind if t.kind in WEIGHTS else "other", "; ".join(extra)))
        for _a, _b, expr in pkg.constraint_expressions:
            items.append(_item(pkg.name, "(control flow)", " ".join(expr.split())[:70], "constraint_expression"))

    if procedures:
        _size_procedure_calls(items, proc_calls, procedures)

    # ---- package dependencies and migration waves
    written = {w.table: w.package for w in writers}
    deps = {p.name: set() for p in packages}
    for p in packages:
        for tb in reads[p.name]:
            if tb in written and written[tb] != p.name:
                deps[p.name].add(written[tb])
    orchestrators = [p.name for p in packages if p.tasks and all(t.kind in ("execute_package", "ftp", "send_mail", "file_system", "sequence", "expression_task") for t in p.tasks)
                     and any(t.kind != "expression_task" for t in p.tasks)]
    waves, placed, cycles = [], set(orchestrators), []
    remaining = [p.name for p in packages if p.name not in placed]
    while remaining:
        wave = [n for n in remaining if deps[n] <= placed | set(orchestrators)]
        if not wave:
            # Packages that depend on each other cannot be ordered: they move together. Packages that
            # only read from the cycle follow in a later wave.
            def reaches(start, goal, seen):
                return any(n == goal or (n not in seen and not seen.add(n) and reaches(n, goal, seen)) for n in deps[start] if n in remaining)
            wave = [n for n in remaining if reaches(n, n, set())] or list(remaining)
            cycles.append(sorted(wave))
        waves.append(sorted(wave))
        placed |= set(wave)
        remaining = [n for n in remaining if n not in placed]

    # ---- effort
    hpp = effort["hours_per_point"]
    per_pkg = []
    for p in packages:
        its = [i for i in items if i["package"] == p.name]
        by_mode = defaultdict(float)
        for i in its:
            by_mode[i["mode"]] += i["points"]
        pts = sum(by_mode.values())
        hours = sum(by_mode[m] * hpp[m] for m in by_mode) + effort["hours_per_package_fixed"]
        per_pkg.append({
            "package": p.name, "tasks": len(p.tasks),
            "components": sum(len(t.dataflow.components) for t in p.tasks if t.dataflow),
            "points": round(pts, 1), "by_mode": {k: round(v, 1) for k, v in by_mode.items()},
            "hours": round(hours, 1),
            "band": "simple" if pts < 12 else "medium" if pts < 30 else "complex",
            "depends_on": sorted(deps[p.name]),
            "wave": next((i + 1 for i, w in enumerate(waves) if p.name in w), 0),
        })
    total_pts = sum(i["points"] for i in items) or 1
    mode_pts = defaultdict(float)
    for i in items:
        mode_pts[i["mode"]] += i["points"]
    base_hours = sum(x["hours"] for x in per_pkg)
    hours = base_hours * (1 + effort["project_overhead_pct"] / 100)
    rng = effort["range_pct"] / 100
    manual_hours = (total_pts * effort["manual_baseline_hours_per_point"] + effort["hours_per_package_fixed"] * len(packages)) * (1 + effort["project_overhead_pct"] / 100)
    totals = {
        "packages": len(packages), "tasks": sum(len(p.tasks) for p in packages),
        "components": sum(x["components"] for x in per_pkg), "points": round(total_pts, 1),
        "models": len(writers),
        "pct_auto": round(100 * (mode_pts["auto"] + mode_pts["dropped"]) / total_pts),
        "pct_review": round(100 * mode_pts["review"] / total_pts),
        "pct_manual": round(100 * mode_pts["manual"] / total_pts),
        "pct_outside_dbt": round(100 * (mode_pts["ingest"] + mode_pts["orchestration"]) / total_pts),
        "hours": round(hours), "hours_low": round(hours * (1 - rng)), "hours_high": round(hours * (1 + rng)),
        "days_low": round(hours * (1 - rng) / effort["hours_per_day"], 1), "days_high": round(hours * (1 + rng) / effort["hours_per_day"], 1),
        "manual_baseline_hours": round(manual_hours),
        "saving_pct": round(100 * (1 - hours / manual_hours)) if manual_hours else 0,
    }
    hotspots = sorted([i for i in items if i["mode"] == "manual"], key=lambda i: -i["points"])
    return {"items": items, "writers": writers, "edges": edges, "waves": waves, "cycles": cycles, "orchestrators": orchestrators,
            "packages": per_pkg, "totals": totals, "hotspots": hotspots, "effort": effort}


def mermaid(edges):
    def nid(t):
        return re.sub(r"[^A-Za-z0-9]", "_", t)

    def label(t):
        table = sqlx.TableId.parse(t)
        return f"{table.catalog}<br/>{table.in_catalog}"
    cats = defaultdict(set)
    for e in edges:
        for t in (e["src"], e["dst"]):
            cats[sqlx.TableId.parse(t).catalog].add(t)
    out = ["flowchart LR"]
    for cat, ts in sorted(cats.items()):
        out.append(f"  subgraph {nid(cat)}[{cat}]")
        out += [f'    {nid(t)}["{sqlx.TableId.parse(t).in_catalog}"]' for t in sorted(ts)]
        out.append("  end")
    seen = set()
    for e in edges:
        k = (e["src"], e["dst"])
        if k not in seen:
            seen.add(k)
            out.append(f"  {nid(e['src'])} --> {nid(e['dst'])}")
    return "\n".join(out)


PALETTE = ["#0b5cad", "#1f8a5b", "#8a5cd6", "#c98a12", "#5b6b7a", "#c2413b"]


def lineage_svg(edges):
    """Layered left-to-right lineage as inline SVG (no external libraries, works offline)."""
    from html import escape
    pairs = sorted({(e["src"], e["dst"]) for e in edges if e["src"] != e["dst"]})
    nodes = sorted({n for p in pairs for n in p})
    if not nodes:
        return "<p>No table lineage found.</p>"
    ins = {n: [a for a, b in pairs if b == n] for n in nodes}
    depth = {}

    def d(n, stack=()):
        if n in depth:
            return depth[n]
        if n in stack:
            return 0
        depth[n] = 1 + max((d(a, stack + (n,)) for a in ins[n]), default=-1)
        return depth[n]
    for n in nodes:
        d(n)
    cats = sorted({sqlx.TableId.parse(n).catalog for n in nodes})
    colour = {c: PALETTE[i % len(PALETTE)] for i, c in enumerate(cats)}
    cols = {}
    for n in nodes:
        cols.setdefault(depth[n], []).append(n)
    w, h, gx, gy, top = 200, 40, 90, 12, 34
    pos = {}
    order = {}
    for k in sorted(cols):
        # order by average position of parents to reduce crossings
        cols[k].sort(key=lambda n: (sum(order.get(a, 0) for a in ins[n]) / len(ins[n]) if ins[n] else 0, n))
        for i, n in enumerate(cols[k]):
            order[n] = i
            pos[n] = (k * (w + gx) + 4, top + i * (h + gy))
    width = (max(cols) + 1) * (w + gx) - gx + 8
    height = top + max(len(v) for v in cols.values()) * (h + gy) + 6
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" style="max-width:{width}px;min-width:{min(width, 760)}px" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Table lineage">']
    lx = 4
    for c in cats:
        out.append(f'<rect x="{lx}" y="6" width="11" height="11" rx="2" fill="{colour[c]}"/><text x="{lx + 16}" y="16" font-size="12" fill="#5b6b7a">{escape(c)}</text>')
        lx += 30 + 7 * len(c)
    for a, b in pairs:
        x1, y1 = pos[a][0] + w, pos[a][1] + h / 2
        x2, y2 = pos[b][0], pos[b][1] + h / 2
        m = (x1 + x2) / 2
        out.append(f'<path d="M{x1},{y1} C{m},{y1} {m},{y2} {x2},{y2}" fill="none" stroke="#9aa8b6" stroke-width="1.3"/>')
    for n in nodes:
        x, y = pos[n]
        cat, rest = sqlx.TableId.parse(n).catalog, sqlx.TableId.parse(n).in_catalog
        out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="#fff" stroke="{colour[cat]}" stroke-width="1.5"/>'
                   f'<rect x="{x}" y="{y}" width="5" height="{h}" rx="2" fill="{colour[cat]}"/>'
                   f'<text x="{x + 14}" y="{y + 17}" font-size="12.5" font-weight="600" fill="#14202b">{escape(rest)}</text>'
                   f'<text x="{x + 14}" y="{y + 32}" font-size="10.5" fill="#5b6b7a">{escape(cat)}</text>')
    out.append("</svg>")
    return "".join(out)

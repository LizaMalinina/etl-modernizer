"""Run the tool over a folder of packages, one package at a time, and report what broke.

    python tools/corpus_report.py <folder> [--json out.json] [--target duckdb]

For each .dtsx file it runs the three stages separately (parse, assess,
generate) and records the first stage that raised. It then lists, across all
packages that parsed: component and task types that were not recognised,
SSIS expressions that could not be translated with confidence, and the
functions used in those expressions.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import traceback
from collections import Counter
from pathlib import Path

from modernizer import ssisexpr
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import parse_package

DTS = "{www.microsoft.com/SqlServer/Dts}"
FUNC = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
CAST = re.compile(r"\((DT_[A-Z0-9_]+)")


def expressions(pkg):
    """Yield (where, expression) for every SSIS expression the parser exposes."""
    for t in pkg.tasks:
        if not t.dataflow:
            continue
        for c in t.dataflow.components.values():
            for o in c.outputs:
                raw = o.props.get("FriendlyExpression") or o.props.get("Expression")
                if raw:
                    yield f"{pkg.name}/{t.name}/{c.name}/{o.name}", raw
                for name, _dt, p in o.columns:
                    raw = p.get("FriendlyExpression") or p.get("Expression")
                    if raw:
                        yield f"{pkg.name}/{t.name}/{c.name}/{name}", raw


def raw_counts(path):
    """Count executables and data flow components straight from the XML, without the parser."""
    import xml.etree.ElementTree as ET
    root = ET.parse(path).getroot()
    return (sum(1 for e in root.iter(f"{DTS}Executable") if e is not root), sum(1 for _c in root.iter("component")))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--target", default="duckdb")
    ap.add_argument("--show", type=int, default=8, help="how many examples to print per list")
    a = ap.parse_args()
    files = sorted(a.folder.rglob("*.dtsx"))
    stage_fail = {"parse": [], "assess": [], "generate": []}
    clean, unknown_comp, unknown_task, modes = [], Counter(), Counter(), Counter()
    expr_total, expr_unsure, funcs_unsure, funcs_all, unsure_examples = 0, 0, Counter(), Counter(), []
    empty, unaccounted, with_unknown, models, auto_unparsed = [], [], [], 0, []
    for f in files:
        rel = f.relative_to(a.folder).as_posix()
        try:
            pkg = parse_package(f)
        except Exception as e:
            stage_fail["parse"].append((rel, f"{type(e).__name__}: {str(e)[:160]}"))
            continue
        try:
            result = assess([pkg])
        except Exception as e:
            stage_fail["assess"].append((rel, f"{type(e).__name__}: {str(e)[:160]} @ {traceback.extract_tb(e.__traceback__)[-1].name}"))
            continue
        try:
            with tempfile.TemporaryDirectory() as tmp:
                gen = Generator([pkg], result, a.target).run()
                gen.write(tmp)
        except Exception as e:
            stage_fail["generate"].append((rel, f"{type(e).__name__}: {str(e)[:160]} @ {traceback.extract_tb(e.__traceback__)[-1].name}"))
            continue
        clean.append(rel)
        if not pkg.tasks:
            empty.append(rel)
        raw_exec, raw_comp = raw_counts(f)
        got_comp = sum(len(t.dataflow.components) for t in pkg.tasks if t.dataflow)
        if (raw_exec, raw_comp) != (len(pkg.tasks), got_comp):
            unaccounted.append((rel, f"executables {len(pkg.tasks)}/{raw_exec}, components {got_comp}/{raw_comp}"))
        if any(t.kind == "other" for t in pkg.tasks) or any(c.kind == "unknown" for t in pkg.tasks if t.dataflow for c in t.dataflow.components.values()):
            with_unknown.append(rel)
        models += len(gen.models)
        for m in gen.models:
            if m["rank"] == 0 and any("could not parse SQL" in n for n in m["notes"]):
                auto_unparsed.append(f"{rel}: {m['name']}")
        for t in pkg.tasks:
            if t.kind == "other":
                unknown_task[t.exec_type] += 1
            if t.dataflow:
                for c in t.dataflow.components.values():
                    if c.kind == "unknown":
                        unknown_comp[c.class_id or c.props.get("UserComponentTypeName", "?")] += 1
        for i in result["items"]:
            modes[i["mode"]] += 1
        for where, raw in expressions(pkg):
            expr_total += 1
            names = {m.upper() for m in FUNC.findall(raw)} | set(CAST.findall(raw))
            funcs_all.update(names)
            _sql, ok = ssisexpr.translate_expr(raw, a.target)
            if not ok:
                expr_unsure += 1
                funcs_unsure.update(names)
                unsure_examples.append((where, raw))
    n = len(files)
    failed = sum(len(v) for v in stage_fail.values())
    print(f"packages: {n}")
    print(f"ran all three stages without an exception: {len(clean)} ({100 * len(clean) // max(n, 1)}%)")
    for stage, rows in stage_fail.items():
        print(f"failed in {stage}: {len(rows)}")
        reasons = Counter(r.split(" @ ")[0][:110] for _f, r in rows)
        for reason, k in reasons.most_common(a.show):
            print(f"    {k:3} x {reason}")
    print(f"every executable and component in the XML accounted for: {len(clean) - len(unaccounted)} of {n}")
    for rel, why in unaccounted[: a.show]:
        print(f"    {rel}: {why}")
    print(f"packages with at least one unrecognised task or component type: {len(with_unknown)}")
    print(f"draft models: {models}; marked AUTO although their SQL could not be parsed: {len(auto_unparsed)}")
    estates = sorted(d for d in a.folder.iterdir() if d.is_dir())
    estate_fail = []
    for d in estates:
        try:
            from modernizer.dtsx import parse_folder
            pk = parse_folder(d)
            with tempfile.TemporaryDirectory() as tmp:
                Generator(pk, assess(pk), a.target).run().write(tmp)
        except Exception as e:
            estate_fail.append((d.name, f"{type(e).__name__} @ {traceback.extract_tb(e.__traceback__)[-1].name}"))
    print(f"whole-repository runs (all packages of a repository as one estate): {len(estates) - len(estate_fail)} of {len(estates)} completed")
    for name, why in estate_fail:
        print(f"    {name}: {why}")
    print(f"packages with no tasks found: {len(empty)}")
    print(f"items by mode: {dict(modes.most_common())}")
    print(f"unrecognised component types: {sum(unknown_comp.values())} in {len(unknown_comp)} kinds")
    for k, v in unknown_comp.most_common(a.show * 3):
        print(f"    {v:3} x {k}")
    print(f"unrecognised task types: {sum(unknown_task.values())} in {len(unknown_task)} kinds")
    for k, v in unknown_task.most_common(a.show * 3):
        print(f"    {v:3} x {k}")
    print(f"SSIS expressions: {expr_total}, not translated with confidence: {expr_unsure}")
    print(f"functions and casts in all expressions: {dict(funcs_all.most_common(40))}")
    print(f"functions and casts in flagged expressions: {dict(funcs_unsure.most_common(40))}")
    for where, raw in unsure_examples[: a.show]:
        print(f"    {where}: {raw[:140]}")
    if a.json:
        a.json.write_text(json.dumps({
            "packages": n, "clean": len(clean), "failed": failed,
            "stage_fail": {k: v for k, v in stage_fail.items()},
            "empty": empty, "modes": dict(modes), "unaccounted": unaccounted, "with_unknown": len(with_unknown),
            "models": models, "auto_unparsed": auto_unparsed, "estates": len(estates), "estate_fail": estate_fail,
            "unknown_components": dict(unknown_comp), "unknown_tasks": dict(unknown_task),
            "expressions": expr_total, "expressions_unsure": expr_unsure,
            "functions_all": dict(funcs_all), "functions_unsure": dict(funcs_unsure),
            "unsure_examples": unsure_examples,
        }, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

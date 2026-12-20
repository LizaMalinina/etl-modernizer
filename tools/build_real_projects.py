"""Generate a DuckDB project for each package and build it with dbt against empty stand-in tables.

    python tools/build_real_projects.py <folder> [--json out.json] [--keep work_dir]

Answers one question: is the generated SQL valid? Every package is generated
on its own, its source tables are created empty with the columns and types the
package mentions (modernizer.standin), and `dbt build` runs. Models are counted
as built or failed, split by the status the generator gave them. A model marked
AUTO or REVIEW that does not build is a defect of the generator.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from dbt.cli.main import dbtRunner

from modernizer import standin
from modernizer.assess import assess
from modernizer.dbtgen import STATUS, Generator
from modernizer.dtsx import parse_folder


def category(message):
    m = " ".join((message or "").split())
    for needle, label in [
        ("Parser Error", "SQL syntax error"),
        ("Referenced column", "column not found"),
        ("does not have a column", "column not found"),
        ("not found in FROM clause", "column not found"),
        ("Table with name", "table not found"),
        ("Catalog Error", "catalog error"),
        ("No function matches", "function or type mismatch"),
        ("Cannot compare", "function or type mismatch"),
        ("Conversion Error", "function or type mismatch"),
        ("Could not choose a best candidate", "function or type mismatch"),
        ("Ambiguous reference", "ambiguous column"),
        ("duplicate", "duplicate column"),
        ("Compilation Error", "dbt compilation error"),
    ]:
        if needle.lower() in m.lower():
            return label
    return "other: " + m[:60]


def build_one(packages, work):
    """Generate, create stand-ins and build. Returns [(model, status label, built?, message)]."""
    result = assess(packages)
    gen = Generator(packages, result, "duckdb").run()
    proj = work / "dbt_project"
    gen.write(proj)
    profile, _untyped = standin.create(gen, packages, work / "standin")
    (proj / "profiles.yml").write_text(profile, encoding="utf-8")
    if not gen.models:
        return []
    res = dbtRunner().invoke(["build", "--project-dir", str(proj), "--profiles-dir", str(proj), "--quiet", "--log-level", "none",
                              "--no-partial-parse", "--target-path", str(work / "target"),
                              "--log-path", str(work / "logs")])
    rank = {m["name"]: STATUS[m["rank"]] for m in gen.models}
    if res.result is None or not hasattr(res.result, "results"):
        why = str(res.exception)[:300] if res.exception else "dbt did not return results"
        return [(name, label, False, why) for name, label in rank.items()]
    seen, out = set(), []
    for r in res.result.results:
        if r.node.resource_type == "model" and r.node.name in rank:
            seen.add(r.node.name)
            ok = str(r.status) in ("success", "RunStatus.Success")
            out.append((r.node.name, rank[r.node.name], ok, "" if ok else (r.message or str(r.status))))
    out += [(name, label, False, "skipped or not run") for name, label in rank.items() if name not in seen]
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--keep", type=Path, help="keep the generated projects in this folder")
    ap.add_argument("--show", type=int, default=12)
    a = ap.parse_args()
    packages = parse_folder(a.folder)
    seen, rows = set(), []
    base = a.keep or Path(tempfile.mkdtemp(prefix="modernizer_build_"))
    for i, pkg in enumerate(packages):
        digest = hashlib.sha256(Path(pkg.path).read_bytes()).hexdigest()
        if digest in seen:  # build copies of the same file
            continue
        seen.add(digest)
        work = base / f"{i:03d}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            for model, label, ok, msg in build_one([pkg], work):
                rows.append({"package": pkg.name, "model": model, "status": label, "built": ok, "error": category(msg) if not ok else "", "message": " ".join(msg.split())[:400]})
        except Exception as e:  # a crash is a result too
            rows.append({"package": pkg.name, "model": "(generation)", "status": "CRASH", "built": False, "error": f"{type(e).__name__}", "message": str(e)[:400]})
    if not a.keep:
        shutil.rmtree(base, ignore_errors=True)
    total = Counter(r["status"] for r in rows)
    built = Counter(r["status"] for r in rows if r["built"])
    print(f"distinct packages: {len(seen)}; models: {len(rows)}; built: {sum(built.values())}")
    for label in sorted(total):
        print(f"  {label:20} built {built[label]:3} of {total[label]:3}")
    errors = Counter((r["status"], r["error"]) for r in rows if not r["built"])
    print("failures by status and cause:")
    for (label, err), n in errors.most_common():
        print(f"  {n:3} {label:20} {err}")
    for r in [r for r in rows if not r["built"] and r["status"] != STATUS[2]][: a.show]:
        print(f"    {r['package']} / {r['model']} [{r['status']}]: {r['message'][:230]}")
    if a.json:
        a.json.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

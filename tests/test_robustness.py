"""One unusual package must not stop the run, and a wrong argument must end in a message (issue 28)."""
from pathlib import Path

import pytest
from test_outputs import flow_component

from modernizer import estate, report
from modernizer.assess import assess
from modernizer.cli import main
from modernizer.dbtgen import Generator
from modernizer.dtsx import (
    Connection,
    DataFlow,
    Package,
    Task,
    parse_folder,
)

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "ssis"
DTS = 'xmlns:DTS="www.microsoft.com/SqlServer/Dts"'


def flow_package(name, *components, edges):
    flow = DataFlow(components={c.ref: c for c in components}, edges=edges)
    return Package(name, f"{name}.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Flow", "dataflow", "", dataflow=flow)], [])


def source_and_destination():
    return (flow_component("Src", "source", {"OpenRowset": "[stg].[S]"}, outs=[("k", {})]),
            flow_component("Dst", "destination", {"OpenRowset": "[dw].[T]"}, ins=["k"], col_map=[("k", "k", "i4")]))


def test_a_package_the_tool_fails_on_becomes_manual_work_and_the_others_are_still_assessed():
    source, destination = source_and_destination()
    good = flow_package("Good", source, destination, edges=[("Src", "Out", "Dst")])
    bad = flow_package("Bad", source, destination, edges=[("Gone", "Out", "Dst")])  # a path from a component that does not exist
    with pytest.raises(KeyError):
        assess([good, bad])  # this is what stopped the whole run
    packages, failed = estate.isolate([good, bad], "duckdb")
    assert [name for name, _reason in failed] == ["Bad"] and "KeyError" in failed[0][1]
    result = assess(packages)
    assert [(i["package"], i["kind"], i["mode"]) for i in result["items"] if i["package"] == "Bad"] == [("Bad", "unreadable_package", "manual")]
    assert [m.package for m in Generator(packages, result, "duckdb").run().models] == ["Good"]


PIPELINE = f"""<DTS:Executable {DTS} DTS:refId="Package" DTS:ObjectName="P" DTS:ExecutableType="Microsoft.Package"><DTS:Executables>
  <DTS:Executable DTS:refId="Package\\DF" DTS:ExecutableType="Microsoft.Pipeline" DTS:ObjectName="DF"><DTS:ObjectData><pipeline><components>
    <component refId="Package\\DF\\Src" componentClassID="Microsoft.OLEDBSource" name="Src"><properties><property name="OpenRowset">[stg].[S]</property><property name="AccessMode">0</property></properties>
      <outputs><output name="Out"><outputColumns><outputColumn name="k" dataType="i4"/></outputColumns></output></outputs></component>
    <component refId="Package\\DF\\Dst" componentClassID="Microsoft.OLEDBDestination" name="Dst"><properties><property name="OpenRowset">[dw].[T]</property><property name="AccessMode">0</property></properties>
      <inputs><input name="In"><inputColumns><inputColumn cachedName="k"/></inputColumns></input></inputs></component>
  </components><paths>
    <path startId="Package\\DF\\Src.Outputs[Out]" endId="Package\\DF\\Dst.Inputs[In]"/>
    <path startId="Package\\DF\\Removed.Outputs[Out]" endId="Package\\DF\\Dst.Inputs[In]"/>
  </paths></pipeline></DTS:ObjectData></DTS:Executable></DTS:Executables></DTS:Executable>"""


def test_a_path_that_names_a_missing_component_is_scored_and_nothing_else_breaks(tmp_path):
    (tmp_path / "p.dtsx").write_text(PIPELINE, encoding="utf-8")
    packages = parse_folder(tmp_path)
    flow = packages[0].tasks[0].dataflow
    assert len(flow.edges) == 1 and flow.dangling == [("Package\\DF\\Removed.Outputs[Out]", "Package\\DF\\Dst.Inputs[In]")]
    result = assess(packages)
    assert [(i["kind"], i["mode"]) for i in result["items"] if i["kind"] == "dangling_path"] == [("dangling_path", "manual")]
    assert len(Generator(packages, result, "duckdb").run().models) == 1


def test_components_that_feed_each_other_end_in_manual_work_not_in_a_recursion_error():
    source, destination = source_and_destination()
    first = flow_component("A", "derived", {}, outs=[("x", {"FriendlyExpression": "k + 1"})], ins=["k"])
    second = flow_component("B", "derived", {}, outs=[("y", {"FriendlyExpression": "k + 2"})], ins=["k"])
    package = flow_package("Loop", source, first, second, destination, edges=[("Src", "Out", "A"), ("B", "Out", "A"), ("A", "Out", "B"), ("B", "Out", "Dst")])
    packages, failed = estate.isolate([package], "duckdb")
    assert failed == []
    model = Generator(packages, assess(packages), "duckdb").run().models[0]
    assert model.rank == 2 and any("a data flow cannot be a loop" in note for note in model.notes)


def test_containers_nested_thousands_deep_are_an_unreadable_package_not_a_crash(tmp_path):
    depth = 3000
    opening = "".join(f'<DTS:Executables><DTS:Executable DTS:refId="c{i}" DTS:ObjectName="c{i}" DTS:ExecutableType="STOCK:SEQUENCE">' for i in range(depth))
    closing = "</DTS:Executable></DTS:Executables>" * depth
    (tmp_path / "deep.dtsx").write_text(f'<DTS:Executable {DTS} DTS:ObjectName="Deep">{opening}{closing}</DTS:Executable>', encoding="utf-8")
    package = parse_folder(tmp_path)[0]
    assert [task.kind for task in package.tasks] == ["unreadable_package"] and "RecursionError" in package.tasks[0].note


def test_a_very_long_table_name_still_gives_files_that_can_be_written(tmp_path):
    name = "T" + "x" * 300
    source = flow_component("Src", "source", {"OpenRowset": f"[stg].[{name}]"}, outs=[("k", {})])
    destination = flow_component("Dst", "destination", {"OpenRowset": f"[dw].[Dim{name}]"}, ins=["k"], col_map=[("k", "k", "i4")])
    other = flow_component("Dst2", "destination", {"OpenRowset": f"[dw].[Dim{name}y]"}, ins=["k"], col_map=[("k", "k", "i4")])
    packages = [flow_package("Long", source, destination, other, edges=[("Src", "Out", "Dst"), ("Src", "Out", "Dst2")])]
    gen = Generator(packages, assess(packages), "duckdb").run()
    names = [m.name for m in gen.models] + list(gen.staging.values())
    assert all(len(n) <= 100 for n in names) and len(set(names)) == 3  # two tables that differ in their last letter keep different names
    gen.write(tmp_path / "project")
    assert len(list((tmp_path / "project").rglob("*.sql"))) == 3


# ---- command line
def stopped(arguments, capsys):
    with pytest.raises(SystemExit) as stop:
        main(arguments)
    captured = capsys.readouterr()
    return stop.value.code, captured.err, captured.out


def test_a_wrong_argument_ends_in_one_line_and_exit_code_2(tmp_path, capsys):
    (tmp_path / "bad.yml").write_text("hours_per_point: [1, 2", encoding="utf-8")
    (tmp_path / "typo.yml").write_text("hours_per_pont: {auto: 1}\nhours_per_point: {automatic: 1}\n", encoding="utf-8")
    (tmp_path / "list.yml").write_text("- 1\n- 2\n", encoding="utf-8")
    cases = [
        (["assess", str(tmp_path / "nowhere")], "does not exist"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--effort", str(tmp_path / "missing.yml")], "effort file"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--effort", str(tmp_path / "bad.yml")], "could not be read as YAML"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--effort", str(tmp_path / "typo.yml")], "hours_per_pont, hours_per_point.automatic"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--data-lifetime", str(tmp_path / "list.yml")], "must hold a mapping"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--procedures", str(tmp_path / "no_procs")], "procedure folder"),
        (["assess", str(SAMPLES), "--out", str(tmp_path / "o"), "--ddl", str(tmp_path / "no.sql")], "table definition"),
        (["crypto", "--ssis", str(tmp_path / "nowhere")], "does not exist"),
        (["reconcile-diff", str(tmp_path / "a.csv"), str(tmp_path / "b.csv")], "result file"),
        (["reconcile-queries", "--old-table", "a.b.c", "--new-table", "x", "--columns", "k:number"], "unknown column class"),
        (["column-impact", str(tmp_path / "nowhere"), "a.b.c.d"], "does not exist"),
    ]
    for arguments, message in cases:
        code, err, _out = stopped(arguments, capsys)
        assert code == 2 and message in err and "Traceback" not in err and len(err.strip().splitlines()) == 1, arguments
    assert not (tmp_path / "o").exists()  # nothing is written when the command cannot run


def test_reconcile_diff_tells_a_difference_from_a_command_that_could_not_run(tmp_path, capsys):
    (tmp_path / "old.csv").write_text("row_count,3\n", encoding="utf-8")
    (tmp_path / "new.csv").write_text("row_count,4\n", encoding="utf-8")
    assert stopped(["reconcile-diff", str(tmp_path / "old.csv"), str(tmp_path / "new.csv")], capsys)[0] == 1
    main(["reconcile-diff", str(tmp_path / "old.csv"), str(tmp_path / "old.csv")])  # no difference: returns, exit code 0


def test_the_version_is_printed_and_a_second_run_replaces_the_draft_and_says_so(tmp_path, capsys):
    code, _err, out = stopped(["--version"], capsys)
    assert code == 0 and out.startswith("modernizer ")
    main(["assess", str(SAMPLES), "--out", str(tmp_path)])
    (tmp_path / "dbt_project" / "models" / "my_edit.sql").write_text("select 1", encoding="utf-8")
    (tmp_path / "reconciliation" / "old" / "stale.sql").write_text("select 1", encoding="utf-8")
    capsys.readouterr()
    main(["assess", str(SAMPLES), "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert "replacing" in out and "edit a copy of the draft" in out
    assert not (tmp_path / "dbt_project" / "models" / "my_edit.sql").exists() and not (tmp_path / "reconciliation" / "old" / "stale.sql").exists()


def test_the_report_date_can_be_fixed_so_that_two_runs_are_identical(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1767225600")  # 2026-01-01
    assert report.report_date().isoformat() == "2026-01-01"
    for run in ("a", "b"):
        main(["assess", str(SAMPLES), "--out", str(tmp_path / run)])
    first = {p.relative_to(tmp_path / "a").as_posix(): p.read_bytes() for p in (tmp_path / "a").rglob("*") if p.is_file()}
    second = {p.relative_to(tmp_path / "b").as_posix(): p.read_bytes() for p in (tmp_path / "b").rglob("*") if p.is_file()}
    assert first == second and "report.html" in first and b"2026-01-01" in first["report.html"]
    monkeypatch.delenv("SOURCE_DATE_EPOCH")
    assert report.report_date() >= report.date(2026, 12, 21)


def test_an_element_without_a_name_or_an_id_gets_the_empty_string_not_none(tmp_path):
    """The dataclasses say these are text. A file that leaves one out is still parsed, and they are still text."""
    nameless = PIPELINE.replace(' name="Src"', "").replace('<output name="Out">', "<output>").replace(' DTS:ObjectName="DF"', "")
    (tmp_path / "p.dtsx").write_text(nameless, encoding="utf-8")
    task = parse_folder(tmp_path)[0].tasks[0]
    source = task.dataflow.components["Package\\DF\\Src"]
    assert (task.name, source.name, [output.name for output in source.outputs]) == ("", "", [""])
    result = assess(parse_folder(tmp_path))  # and nothing downstream trips over it
    assert result["totals"]["packages"] == 1

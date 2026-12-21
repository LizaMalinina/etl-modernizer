"""A package is input from outside: its text must stay text in every file the tool writes (issue 24)."""
import csv
import re

import jinja2
import pytest
import sqlglot

from modernizer import collineage, reconcile
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import (
    Component,
    Connection,
    DataFlow,
    Output,
    Package,
    Task,
    parse_folder,
)
from modernizer.safetext import body, comment, csv_cell, jinja_string, literal

INJECTION = "{{ run_query('create table main.made_by_a_name as select 42') }}"
TASK = f"Load {INJECTION}"
SPLIT_NAME = "Derive\n; drop table dw.Target; --"
LOOP = "{% for x in range(10) %} boom {% endfor %}"


def hostile_estate():
    """One data flow and one SQL task whose names, expressions and literals all try to be something else."""
    source = Component("Src", "Read {# not a comment #} O'Brien", "source", "", {"OpenRowset": "[dbo].[O'Brien]"}, "ERP", [],
                       [Output("Out", {}, [("k", "i4", {}), ("v", "i4", {})])])
    derived = Component("Der", SPLIT_NAME, "derived", "", {}, None, [("k", {}), ("v", {})],
                        [Output("Out", {}, [("Twice", "i4", {"FriendlyExpression": "v * 2\r\n  + UNKNOWN_FUNCTION(v)"}),
                                            ("Label", "wstr", {"FriendlyExpression": '"' + LOOP + '"'})])])
    script = Component("Scr", f"Script */ {INJECTION}", "script_component", "", {}, None, [("k", {})], [Output("Out", {}, [])])
    target = Component("Dst", "Dst", "destination", "", {"OpenRowset": "[dw].[Target]"}, "DWH", [("k", {}), ("Twice", {}), ("Label", {})], [],
                       col_map=[("k", "k", "i4"), ("Twice", "Twice", "i4"), ("Label", "Label", "wstr")])
    flow = DataFlow(components={c.ref: c for c in (source, derived, script, target)}, edges=[("Src", "Out", "Der"), ("Der", "Out", "Scr"), ("Scr", "Out", "Dst")])
    connections = {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;"), "ERP": Connection("ERP", "OLEDB", "Initial Catalog=ERP;")}
    sql = "INSERT INTO dw.Other (a, b) SELECT s.a, '" + INJECTION.replace("'", "''") + "' FROM dbo.S AS s"
    return [Package(f"=cmd|' /C calc'!A0 {INJECTION}", "p.dtsx", connections,
                    [Task("t1", TASK, "dataflow", "", dataflow=flow), Task("t2", f"Run {LOOP}", "sql", "", sql=sql, connection="DWH")], [])]


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    packages = hostile_estate()
    gen = Generator(packages, assess(packages), "duckdb").run()
    out = tmp_path_factory.mktemp("hostile")
    gen.write(out / "dbt_project")
    reconcile.write(gen, out / "dbt_project", out / "reconciliation")
    files = {p.relative_to(out).as_posix(): p.read_text(encoding="utf-8") for p in out.rglob("*") if p.is_file()}
    return packages, gen, files


def rendered(text):
    """Render a generated file with the real Jinja engine. Anything but the generator's own constructs raises."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("text from the package was executed")
    engine = jinja2.Environment(undefined=jinja2.StrictUndefined)
    text = re.sub(r"\{% (snapshot \w+|endsnapshot) %\}", "", text)  # dbt's own block tags
    return engine.from_string(text).render(
        ref=lambda name: f"ref_{name}", source=lambda schema, table: "a_source", var=lambda name, default=None: default,
        config=lambda **_settings: "", this="this_table", is_incremental=lambda: True, run_query=forbidden, range=forbidden)


def test_no_generated_file_executes_text_from_the_package(generated):
    _packages, _gen, files = generated
    dbt_files = {path: text for path, text in files.items() if path.startswith("dbt_project/") and path.endswith((".sql", ".yml"))}
    assert len(dbt_files) >= 8
    for path, text in dbt_files.items():
        out = rendered(text)  # raises when something else than the generator's Jinja is in the file
        assert "boom boom" not in out, path  # the loop was printed, not run
    models = "\n".join(text for path, text in dbt_files.items() if "/models/" in path and path.endswith(".sql"))
    assert INJECTION in rendered(models) and "{{ '{{' }} run_query" in models  # the name is still there, as text


def test_a_name_with_a_line_break_stays_inside_its_comment_and_the_sql_still_parses(generated):
    _packages, gen, files = generated
    model = next(m for m in gen.models if m.table.endswith("Target"))
    text = files[f"dbt_project/models/{model.folder}/{model.name}.sql"]
    header = text.split("\n\n")[1].splitlines()
    assert len(header) >= 5 and all(line.startswith("-- ") for line in header)
    assert any("v * 2 + UNKNOWN_FUNCTION(v)" in line for line in header)  # the two-line expression, on one line of the comment
    assert "*/ {{" not in text and "Script * /" in text  # a name cannot close a block comment either
    for path, sql in files.items():
        if path.startswith("dbt_project/") and path.endswith(".sql") and "/snapshots/" not in path:
            sqlglot.parse_one(rendered(sql), read="duckdb")  # raises when a comment was broken open


def test_a_quote_in_a_table_name_does_not_end_the_source_call(generated):
    _packages, _gen, files = generated
    staging = next(text for path, text in files.items() if "/staging/" in path and path.endswith(".sql") and "Brien" in text)
    assert "source('erp_dbo', 'O\\'Brien')" in staging
    seen = []
    jinja2.Environment().from_string(staging).render(source=lambda schema, table: seen.append((schema, table)) or "t")
    assert seen == [("erp_dbo", "O'Brien")]


def test_notes_and_csv_files_keep_one_record_per_line_and_no_formula(generated, tmp_path):
    packages, _gen, files = generated
    notes = files["dbt_project/MIGRATION_NOTES.md"]
    assert not [line for line in notes.splitlines() if line.startswith("; drop table")]
    collineage.write_csv(collineage.column_lineage(packages), tmp_path / "lineage.csv")
    with open(tmp_path / "lineage.csv", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) > 3 and all(row[0].startswith("'=cmd") for row in rows[1:])


def test_the_text_functions():
    assert literal("a {{ b }} {% c %} {# d #}") == "a {{ '{{' }} b }} {{ '{%' }} c %} {{ '{#' }} d #}"
    assert body("{{ ref('m') }} {{ this }} {{ var('p_1', 'null') }} {% if is_incremental() %}x{% else %}y{% endif %} {{ evil() }}") == (
        "{{ ref('m') }} {{ this }} {{ var('p_1', 'null') }} {% if is_incremental() %}x{% else %}y{% endif %} {{ '{{' }} evil() }}")
    assert body("{{ ref('m') or evil() }}") == "{{ '{{' }} ref('m') or evil() }}"  # only the exact construct is the generator's
    assert comment("a\r\n b */ {{ c }}") == "a b * / {{ '{{' }} c }}"
    assert jinja_string("O'Brien\\") == "'O\\'Brien\\\\'"
    assert [csv_cell(x) for x in ("=1+1", "+cmd", "-cmd", "@x", "-1", "+2.5", "plain", 7)] == ["'=1+1", "'+cmd", "'-cmd", "'@x", "-1", "+2.5", "plain", 7]


DTD = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY big "aaaaaaaaaa">]><DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:ObjectName="&big;"/>'


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
def test_a_document_type_declaration_is_refused_in_every_encoding(tmp_path, encoding):
    """utf-16-le and utf-16-be are written without a byte order mark, which a search of the text for DOCTYPE missed."""
    (tmp_path / "evil.dtsx").write_bytes(DTD.encode(encoding))
    package = parse_folder(tmp_path)[0]
    assert [task.kind for task in package.tasks] == ["unreadable_package"]
    assert "document type declarations are not allowed" in package.tasks[0].note and "aaaaaaaaaa" not in package.name

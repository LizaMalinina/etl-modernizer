"""Stored procedure sizing from source (the WideWorldImporters procedures, see fixtures/real/ATTRIBUTION.md)."""
from pathlib import Path

from modernizer import procs
from modernizer.assess import assess
from modernizer.dtsx import parse_folder

REAL = Path(__file__).resolve().parent / "fixtures" / "real" / "sql-server-samples"


def test_names_are_normalised():
    assert procs.normalise("[Integration].[GetLineageKey]") == "integration.getlineagekey"
    assert procs.normalise("usp_Load") == "dbo.usp_load"
    assert procs.called_procedure("EXEC Integration.GetCityUpdates ?, ?;") == "integration.getcityupdates"
    assert procs.called_procedure("exec @rc = [dbo].[usp_Load] 1") == "dbo.usp_load"
    assert procs.called_procedure("SELECT 1") is None


def test_inventory_ignores_comments_strings_and_temp_tables(tmp_path):
    (tmp_path / "p.sql").write_text("""
        CREATE PROCEDURE dbo.Demo AS
        BEGIN
            -- UPDATE in a comment does not count
            INSERT INTO #work SELECT 'DELETE me' FROM dbo.A;   /* MERGE neither */
            UPDATE dbo.B SET x = 1;
            MERGE dbo.C AS t USING #work AS s ON t.id = s.id WHEN MATCHED THEN UPDATE SET x = 2;
        END
        GO
        CREATE PROC dbo.ReadOnly AS SELECT * FROM dbo.A;
    """, encoding="utf-8")
    found = procs.load(tmp_path)
    demo = found["dbo.demo"]
    assert (demo.counts["insert"], demo.counts["delete"], demo.counts["merge"], demo.counts["temp_table"]) == (0, 0, 1, 1)
    # UPDATE dbo.B and the UPDATE branch of the MERGE; the comment and the string are ignored
    assert demo.counts["update"] == 2 and demo.changes_data and demo.points == 2 * 3 + 4 + 1
    assert not found["dbo.readonly"].changes_data and found["dbo.readonly"].points == 2


def test_wide_world_importers_calls_are_sized_from_source():
    pk = parse_folder(REAL)
    library = procs.load(REAL / "procedures")
    assert len(library) == 29
    flat, sized = assess(pk), assess(pk, procedures=library)
    opaque = [i for i in flat["items"] if i["kind"] in ("sql_exec_proc", "source_proc")]
    assert len(opaque) == 53 and not [i for i in sized["items"] if i["kind"] in ("sql_exec_proc", "source_proc")]
    by_kind = {k: [i for i in sized["items"] if i["kind"] == k] for k in ("proc_dml", "proc_query", "proc_repeat")}
    first_calls = by_kind["proc_dml"] + by_kind["proc_query"]
    # every call is either the first call of a procedure (sized from its body) or a repeat
    assert len(first_calls) + len(by_kind["proc_repeat"]) == 53 and len(by_kind["proc_repeat"]) >= 24
    assert all("sized from" in i["note"] for i in first_calls)
    notes = {i["note"].split("; ")[1].split(" sized")[0]: i for i in first_calls}
    assert notes["integration.getlastetlcutofftime"]["kind"] == "proc_query"  # only returns a value
    city = notes["integration.getcityupdates"]  # builds its result with cursors over temporal history
    assert city["kind"] == "proc_dml" and "cursor" in city["note"] and city["points"] > 6
    assert sum(i["points"] for i in sized["items"]) != sum(i["points"] for i in flat["items"])

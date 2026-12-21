"""What the tool hands over: effort figures, the HTML report, the lineage picture, the command line, generated SQL."""
import json
from pathlib import Path

import pytest

from modernizer import crypto
from modernizer.assess import assess
from modernizer.cli import main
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
from modernizer.report import lineage_svg, render

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "ssis"
MODES = ("auto", "review", "manual", "ingest", "orchestration", "dropped")
FLAT = {"hours_per_point": dict.fromkeys(MODES, 1.0), "hours_per_package_fixed": 0, "project_overhead_pct": 0, "range_pct": 50,
        "manual_baseline_hours_per_point": 2.0, "hours_per_day": 8}


@pytest.fixture(scope="module")
def packages():
    return parse_folder(SAMPLES)


def test_effort_hours_follow_the_rates_and_nothing_else(packages):
    """With every rate at one hour per point and no extras, the hours are the points."""
    result = assess(packages, FLAT)
    totals, points = result["totals"], sum(i["points"] for i in result["items"])
    assert totals["points"] == round(points, 1)
    assert totals["hours"] == pytest.approx(points, abs=1)  # per-package hours are rounded to a tenth before they are summed
    assert totals["hours_low"] == pytest.approx(points * 0.5, abs=1) and totals["hours_high"] == pytest.approx(points * 1.5, abs=1)
    assert totals["manual_baseline_hours"] == pytest.approx(points * 2, abs=1) and totals["saving_pct"] == 50
    assert totals["days_low"] == pytest.approx(points * 0.5 / 8, abs=0.2)
    # doubling one rate adds exactly the points of that mode
    manual = sum(i["points"] for i in result["items"] if i["mode"] == "manual")
    doubled = dict(FLAT, hours_per_point=dict(FLAT["hours_per_point"], manual=2.0))
    assert assess(packages, doubled)["totals"]["hours"] == pytest.approx(points + manual, abs=1)
    # fixed hours per package come before the overhead percentage
    loaded = dict(FLAT, hours_per_package_fixed=10, project_overhead_pct=100)
    assert assess(packages, loaded)["totals"]["hours"] == pytest.approx((points + 10 * len(packages)) * 2, abs=1)
    assert sum(p["hours"] for p in result["packages"]) == pytest.approx(points, abs=0.5)


def test_mode_shares_are_the_shares_of_the_points(packages):
    result = assess(packages)
    by_mode = {m: sum(i["points"] for i in result["items"] if i["mode"] == m) for m in MODES}
    total, t = sum(by_mode.values()), result["totals"]
    assert {i["mode"] for i in result["items"]} <= set(MODES)  # every item is in exactly one of the six modes
    assert t["pct_auto"] == round(100 * (by_mode["auto"] + by_mode["dropped"]) / total)
    assert t["pct_review"] == round(100 * by_mode["review"] / total) and t["pct_manual"] == round(100 * by_mode["manual"] / total)
    assert t["pct_outside_dbt"] == round(100 * (by_mode["ingest"] + by_mode["orchestration"]) / total)


def test_report_shows_every_package_and_model_and_treats_names_as_text(packages):
    result = assess(packages)
    gen = Generator(packages, result, "duckdb").run()
    result["hotspots"][0]["note"] = 'a note with <script>alert(1)</script> & "quotes"'
    html = render(result, gen, crypto.inventory(packages, {}, [], None), "duckdb", title="Estate <one> & two")
    assert "{{" not in html and "{%" not in html  # nothing left unrendered
    assert all(f"<b>{p.name}</b>" in html for p in packages) and all(f"{m.folder}/{m.name}" in html for m in gen.models)
    assert "<title>Estate &lt;one&gt; &amp; two</title>" in html and "<script>" not in html and "&lt;script&gt;" in html
    assert html.count("<svg") == 1 and "DuckDB with dbt" in html  # the lineage picture is markup, on purpose
    totals = result["totals"]
    assert f">{totals['pct_manual']}%<" in html and f"{round(totals['days_low'])}–{round(totals['days_high'])} days" in html


def test_lineage_picture_has_a_box_per_table_and_survives_a_cycle():
    assert lineage_svg([]) == "<p>No table lineage found.</p>"
    edges = [{"src": "DWH.stg.A", "dst": "DWH.dw.B"}, {"src": "DWH.dw.B", "dst": "Other.dw.C & D"}, {"src": "Other.dw.C & D", "dst": "DWH.dw.B"},
             {"src": "DWH.dw.B", "dst": "DWH.dw.B"}]
    svg = lineage_svg(edges)
    assert svg.startswith("<svg") and svg.count('font-weight="600"') == 3  # one labelled box per table; the self-reference adds none
    assert ">stg.A<" in svg and ">dw.B<" in svg and ">dw.C &amp; D<" in svg and svg.count("<path") == 3
    assert lineage_svg(edges) == svg  # the same edges give the same picture


def test_assess_command_writes_every_output(tmp_path, capsys):
    main(["assess", str(SAMPLES), "--out", str(tmp_path), "--target", "duckdb", "--title", "Sample estate"])
    out = capsys.readouterr().out
    for name in ("report.html", "assessment.json", "lineage.mmd", "crypto_inventory.csv", "column_lineage.csv",
                 "dbt_project/dbt_project.yml", "dbt_project/MIGRATION_NOTES.md", "reconciliation/RUNBOOK.md", "reconciliation/models.csv"):
        assert (tmp_path / name).is_file(), name
    dump = json.loads((tmp_path / "assessment.json").read_text(encoding="utf-8"))
    assert {"totals", "packages", "items", "edges", "waves", "hotspots", "effort", "models", "crypto", "column_lineage"} <= set(dump)
    assert len(dump["packages"]) == 5 and len(dump["models"]) == 10 and "Sample estate" in (tmp_path / "report.html").read_text(encoding="utf-8")
    assert "5 packages" in out and "10 draft models" in out and "estimated effort:" in out
    assert (tmp_path / "lineage.mmd").read_text(encoding="utf-8").startswith("flowchart LR")
    with pytest.raises(SystemExit) as stopped:
        main(["assess", str(tmp_path / "reconciliation"), "--out", str(tmp_path / "x")])
    assert stopped.value.code == 2 and "no .dtsx files" in capsys.readouterr().err


def test_crypto_command_writes_the_inventory(tmp_path, capsys):
    target = tmp_path / "crypto.csv"
    main(["crypto", "--ssis", str(SAMPLES), "--out", str(target)])
    lines = target.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("priority,asset,") and len(lines) > 4
    assert any("FTP_Partner" in line and line.startswith("P0") for line in lines)  # a plaintext protocol comes first
    assert f"wrote {target}" in capsys.readouterr().out


@pytest.mark.parametrize("group, exposure", [
    ("X25519MLKEM768", "pq-hybrid"), ("x25519", "classical-key-exchange"), ("secp256r1", "classical-key-exchange")])
def test_key_exchange_group_decides_the_exposure(monkeypatch, group, exposure):
    """The live scan asks the openssl program for the group; here the answer is given, so the rule itself is tested."""
    import socket
    import ssl
    import tempfile
    import threading

    from test_modernizer import _self_signed
    cert, key = _self_signed(Path(tempfile.mkdtemp()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)

    def serve():
        for _ in range(3):
            try:
                connection, _address = server.accept()
                with context.wrap_socket(connection, server_side=True) as tls:
                    tls.recv(1)
            except OSError:  # the client closes the connection as soon as the handshake is done
                continue
    threading.Thread(target=serve, daemon=True).start()
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(crypto, "_openssl_group", lambda host, port, timeout: group)
    row = crypto.scan_endpoint({"name": "local", "host": "127.0.0.1", "port": server.getsockname()[1], "confidential_years": 12})
    assert row["exposure"] == exposure and row["key_exchange"] == group


def flow_component(name, kind, props=None, outs=(), ins=(), col_map=()):
    return Component(ref=name, name=name, kind=kind, class_id="", props=props or {}, connection="DWH", in_cols=[(n, {}) for n in ins],
                     outputs=[Output("Out", {}, [(c, "i4", p) for c, p in outs])], col_map=list(col_map))


def generated(*components, edges, edge_inputs=None):
    """(generator, the mart it made) for one data flow."""
    flow = DataFlow(components={c.ref: c for c in components}, edges=edges, edge_inputs=edge_inputs or {})
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Flow", "dataflow", "", dataflow=flow)], [])]
    gen = Generator(packages, assess(packages), "duckdb").run()
    return gen, next(m for m in gen.models if m.folder == "marts")


def mart_of(*components, edges):
    return generated(*components, edges=edges)[1]


def test_a_merge_join_keeps_its_join_type_and_is_never_called_done():
    """A package that states neither inputs nor sort keys: the join condition is left to a person and the model is manual work."""
    model = mart_of(
        flow_component("Orders", "source", {"OpenRowset": "[stg].[Orders]"}, outs=[("OrderID", {}), ("CustomerID", {})]),
        flow_component("Customers", "source", {"OpenRowset": "[stg].[Customers]"}, outs=[("CustomerID", {}), ("Name", {})]),
        flow_component("Join", "merge_join", {"JoinType": "1"}, outs=[("OrderID", {}), ("Name", {})]),
        flow_component("Dest", "destination", {"OpenRowset": "[dw].[FactOrders]"}, ins=["OrderID", "Name"], col_map=[("OrderID", "OrderID", "i4"), ("Name", "Name", "wstr")]),
        edges=[("Orders", "Out", "Join"), ("Customers", "Out", "Join"), ("Join", "Out", "Dest")])
    sql = "\n".join(body for _name, body in model.ctes)
    assert "from orders as a\nleft join customers as b\n    on 1 = 1 /* TODO join keys */" in sql
    assert model.rank == 2 and any("join keys come from the upstream sort order" in note for note in model.notes)


MERGE_JOIN_XML = r"""<component refId="P\F\Join" componentClassID="Microsoft.MergeJoin" name="Join"><properties>
    <property name="JoinType">1</property><property name="NumKeyColumns">1</property><property name="TreatNullsAsEqual">{nulls}</property></properties>
  <inputs>
    <input name="Merge Join Left Input"><inputColumns>
      <inputColumn refId="P\F\Join.Inputs[Merge Join Left Input].Columns[OrderID]" cachedName="OrderID" lineageId="P\F\Orders.Outputs[Out].Columns[OrderID]"/>
      <inputColumn refId="P\F\Join.Inputs[Merge Join Left Input].Columns[CustomerID]" cachedName="CustomerID" {left_key} lineageId="P\F\Orders.Outputs[Out].Columns[CustomerID]"/>
    </inputColumns></input>
    <input name="Merge Join Right Input"><inputColumns>
      <inputColumn refId="P\F\Join.Inputs[Merge Join Right Input].Columns[CustomerID]" cachedName="CustomerID" cachedSortKeyPosition="1" lineageId="P\F\Customers.Outputs[Out].Columns[CustomerID]"/>
      <inputColumn refId="P\F\Join.Inputs[Merge Join Right Input].Columns[Name]" cachedName="Name" lineageId="P\F\Customers.Outputs[Out].Columns[Name]"/>
    </inputColumns></input>
  </inputs>
  <outputs><output name="Out"><outputColumns>
    <outputColumn name="OrderID" dataType="i4"><properties><property name="InputColumnID">#{{P\F\Join.Inputs[Merge Join Left Input].Columns[OrderID]}}</property></properties></outputColumn>
    <outputColumn name="CustomerID" dataType="i4"><properties><property name="InputColumnID">#{{P\F\Join.Inputs[Merge Join Left Input].Columns[CustomerID]}}</property></properties></outputColumn>
    <outputColumn name="CustomerName" dataType="wstr"><properties><property name="InputColumnID">#{{P\F\Join.Inputs[Merge Join Right Input].Columns[Name]}}</property></properties></outputColumn>
  </outputColumns></output></outputs></component>"""


def merge_join_model(nulls="true", left_key='cachedSortKeyPosition="1"', left_connected=True):
    """A left merge join of orders and customers. The path from the right input is listed first in the package."""
    import xml.etree.ElementTree as ET

    from modernizer.dtsx import _component
    join = _component(ET.fromstring(MERGE_JOIN_XML.format(nulls=nulls, left_key=left_key)))
    join.ref = "Join"
    if not left_connected:
        return join, generated(
            flow_component("Customers", "source", {"OpenRowset": "[stg].[Customers]"}, outs=[("CustomerID", {}), ("Name", {})]),
            join,
            flow_component("Dest", "destination", {"OpenRowset": "[dw].[FactOrders]"}, ins=["OrderID"], col_map=[("OrderID", "OrderID", "i4")]),
            edges=[("Customers", "Out", "Join"), ("Join", "Out", "Dest")],
            edge_inputs={("Customers", "Out", "Join"): "Merge Join Right Input", ("Join", "Out", "Dest"): "In"})
    return join, generated(
        flow_component("Orders", "source", {"OpenRowset": "[stg].[Orders]"}, outs=[("OrderID", {}), ("CustomerID", {})]),
        flow_component("Customers", "source", {"OpenRowset": "[stg].[Customers]"}, outs=[("CustomerID", {}), ("Name", {})]),
        join,
        flow_component("Dest", "destination", {"OpenRowset": "[dw].[FactOrders]"}, ins=["OrderID", "CustomerID", "CustomerName"],
                       col_map=[("OrderID", "OrderID", "i4"), ("CustomerID", "CustomerID", "i4"), ("CustomerName", "CustomerName", "wstr")]),
        edges=[("Customers", "Out", "Join"), ("Orders", "Out", "Join"), ("Join", "Out", "Dest")],
        edge_inputs={("Customers", "Out", "Join"): "Merge Join Right Input", ("Orders", "Out", "Join"): "Merge Join Left Input", ("Join", "Out", "Dest"): "In"})


def rows_of(gen, model, tables):
    """Run a generated model in DuckDB. tables: {staging model name: (column definitions, rows)}."""
    import re

    import duckdb
    sql = re.sub(r"\{\{ ref\('([^']+)'\) \}\}", r"\1", gen.render_model(model).split("}}", 1)[1])
    with duckdb.connect() as db:
        for name, (columns, rows) in tables.items():
            db.execute(f"create table {name} ({columns})")
            db.executemany(f"insert into {name} values ({', '.join('?' * len(rows[0]))})", rows)
        return sorted(db.execute(sql).fetchall(), key=lambda row: [(value is None, value) for value in row])  # NULLs last


ORDERS_AND_CUSTOMERS = {"stg_dwh_stg__orders": ("OrderID int, CustomerID int", [(1, 10), (2, None), (3, 30)]),
                        "stg_dwh_stg__customers": ("CustomerID int, Name varchar", [(10, "Ann"), (None, "Nobody")])}


def test_the_parser_states_the_keys_sides_and_columns_of_a_merge_join():
    from modernizer.dtsx import MergeJoin
    join, _made = merge_join_model()
    assert join.merge_join == MergeJoin(
        "left", "Merge Join Left Input", "Merge Join Right Input", keys=(("CustomerID", "CustomerID"),),
        columns=(("OrderID", "left", "OrderID"), ("CustomerID", "left", "CustomerID"), ("CustomerName", "right", "Name")), nulls_match=True)
    real = Path(__file__).resolve().parent / "fixtures" / "real" / "ssis-2017-cookbook" / "Chapter08"
    stated = next(c.merge_join for pkg in parse_folder(real) for t in pkg.tasks for c in (t.dataflow.components.values() if t.dataflow else []) if c.kind == "merge_join")
    assert (stated.join_type, stated.keys, stated.nulls_match, len(stated.columns)) == ("inner", (("CustomerKey", "CustomerKey"),), True, 6)
    assert ("RPrediction", "right", "RPrediction") in stated.columns


def test_a_merge_join_is_generated_from_the_keys_the_package_states():
    """The left input stays on the left whatever the order of the paths, and a NULL key matches a NULL key as in SSIS."""
    _join, (gen, model) = merge_join_model()
    sql = "\n".join(body for _name, body in model.ctes)
    assert "select\n    a.OrderID,\n    a.CustomerID,\n    b.Name as CustomerName\nfrom orders as a\nleft join customers as b\n    on a.CustomerID is not distinct from b.CustomerID" in sql
    assert model.rank == 1 and any("a NULL key matches a NULL key" in note for note in model.notes)
    assert rows_of(gen, model, ORDERS_AND_CUSTOMERS) == [(1, 10, "Ann"), (2, None, "Nobody"), (3, 30, None)]


def test_a_merge_join_that_does_not_match_null_keys_compares_with_equals():
    _join, (gen, model) = merge_join_model(nulls="false")
    assert "on a.CustomerID = b.CustomerID" in "\n".join(body for _name, body in model.ctes) and not model.notes
    assert rows_of(gen, model, ORDERS_AND_CUSTOMERS) == [(1, 10, "Ann"), (2, None, None), (3, 30, None)]


def test_a_merge_join_whose_sort_keys_are_not_all_stated_stays_manual_work():
    join, (_gen, model) = merge_join_model(left_key="")
    assert join.merge_join.keys == () and len(join.merge_join.columns) == 3
    sql = "\n".join(body for _name, body in model.ctes)
    assert "from orders as a\nleft join customers as b\n    on 1 = 1 /* TODO join keys */" in sql and "b.Name as CustomerName" in sql
    assert model.rank == 2 and any("must be filled in" in note for note in model.notes)


def test_a_merge_join_with_an_input_that_nothing_feeds_says_which_one():
    """Seen in a real package: an unfinished exercise with only the right input connected."""
    _join, (_gen, model) = merge_join_model(left_connected=False)
    assert model.rank == 2 and any("nothing is connected to its Merge Join Left Input" in note for note in model.notes)
    assert "on 1 = 1 /* TODO join keys */" in "\n".join(body for _name, body in model.ctes)


AGGREGATE_XML = r"""<component refId="P\F\Agg" componentClassID="Microsoft.Aggregate" name="Agg"><properties/>
  <inputs><input name="In"><inputColumns>
    <inputColumn refId="P\F\Agg.Inputs[In].Columns[Region]" cachedName="Region" lineageId="P\F\S.Outputs[Out].Columns[Region]"/>
    <inputColumn refId="P\F\Agg.Inputs[In].Columns[Amount]" cachedName="Amount" lineageId="P\F\S.Outputs[Out].Columns[Amount]"/>
  </inputColumns></input></inputs>
  <outputs><output name="Out"><outputColumns>
    <outputColumn name="Region" dataType="wstr" length="20"><properties><property name="AggregationColumnId">#{P\F\Agg.Inputs[In].Columns[Region]}</property><property name="AggregationType">0</property></properties></outputColumn>
    <outputColumn name="Total" dataType="numeric" precision="18" scale="2"><properties><property name="AggregationColumnId">#{P\F\Agg.Inputs[In].Columns[Amount]}</property><property name="AggregationType">4</property></properties></outputColumn>
    <outputColumn name="Rows" dataType="i4"><properties><property name="AggregationColumnId">0</property><property name="AggregationType">2</property></properties></outputColumn>
    <outputColumn name="Odd" dataType="i4"><properties><property name="AggregationColumnId">#{P\F\Agg.Inputs[In].Columns[Amount]}</property><property name="AggregationType">42</property></properties></outputColumn>
  </outputColumns></output></outputs></component>"""


def parsed_aggregate():
    import xml.etree.ElementTree as ET

    from modernizer.dtsx import _component
    return _component(ET.fromstring(AGGREGATE_XML))


def test_the_parser_states_what_an_aggregate_computes():
    from modernizer.dtsx import Aggregation, ColumnType
    aggregate = parsed_aggregate()
    assert aggregate.aggregations == [
        Aggregation("Out", "Region", "group by", "Region"), Aggregation("Out", "Total", "sum", "Amount"),
        Aggregation("Out", "Rows", "count all", ""), Aggregation("Out", "Odd", "unknown (42)", "Amount")]
    assert aggregate.stated_type("Out", "Total") == ColumnType("numeric", precision=18, scale=2)


def test_an_aggregate_becomes_a_group_by_and_an_unknown_function_is_not_replaced_by_a_sum():
    aggregate = parsed_aggregate()
    aggregate.ref = aggregate.name = "Totals"
    model = mart_of(
        flow_component("Sales", "source", {"OpenRowset": "[stg].[Sales]"}, outs=[("Region", {}), ("Amount", {})]),
        aggregate,
        flow_component("Dest", "destination", {"OpenRowset": "[dw].[FactTotals]"}, ins=["Region", "Total", "Rows", "Odd"],
                       col_map=[("Region", "Region", "wstr"), ("Total", "Total", "numeric"), ("Rows", "Rows", "i4"), ("Odd", "Odd", "i4")]),
        edges=[("Sales", "Out", "Totals"), ("Totals", "Out", "Dest")])
    sql = " ".join(" ".join(body.split()) for _name, body in model.ctes)
    assert "select Region, sum(Amount) as Total, count(*) as Rows, null /* TODO aggregation unknown (42) of Amount */ as Odd from sales group by Region" in sql
    assert model.rank == 2 and any("aggregation this tool does not know (unknown (42))" in note for note in model.notes)


def test_the_sample_estate_aggregate_is_generated(packages):
    gen = Generator(packages, assess(packages), "duckdb").run()
    balance = next(m for m in gen.models if m.name == "fct_gl_balance")
    sql = " ".join(" ".join(body.split()) for _name, body in balance.ctes)
    assert "sum(Amount) as Amount from apply_allocation_rules group by AccountCode, PeriodKey" in sql


def test_the_parser_reads_length_precision_and_scale():
    from modernizer.dtsx import ColumnType
    real = Path(__file__).resolve().parent / "fixtures" / "real" / "ssis-2017-cookbook" / "Chapter06" / "Solution" / "SSISCookbook"
    address = next(p for p in parse_folder(real) if p.name == "StgAddress")
    convert = next(c for t in address.tasks if t.dataflow for c in t.dataflow.components.values() if c.kind == "convert")
    output = convert.outputs[0].name
    assert convert.stated_type(output, "City") == ColumnType("str", length=30) and convert.stated_type(output, "AddressLine1").length == 60
    assert convert.stated_type(output, "no such column") is None


@pytest.mark.parametrize("target, text, number", [("duckdb", "TEXT(30)", "DECIMAL(12, 3)"), ("fabric", "VARCHAR(30)", "DECIMAL(12, 3)")])
def test_a_conversion_keeps_the_length_and_precision_the_package_states(target, text, number):
    from modernizer.dtsx import ColumnType
    link = "#{Package\\Flow\\S.Outputs[Out].Columns[%s]}"
    convert = flow_component("Convert", "convert", outs=[("CityText", {"SourceInputColumnLineageID": link % "City"}), ("Price", {"SourceInputColumnLineageID": link % "Amount"}),
                                                         ("Bare", {"SourceInputColumnLineageID": link % "Amount"})])
    convert.outputs[0].columns[:] = [("CityText", "str", convert.outputs[0].columns[0][2]), ("Price", "numeric", convert.outputs[0].columns[1][2]),
                                     ("Bare", "numeric", convert.outputs[0].columns[2][2])]
    convert.out_types.update({("Out", "CityText"): ColumnType("str", length=30), ("Out", "Price"): ColumnType("numeric", precision=12, scale=3)})
    flow = DataFlow(components={c.ref: c for c in (
        flow_component("S", "source", {"OpenRowset": "[stg].[S]"}, outs=[("City", {}), ("Amount", {})]), convert,
        flow_component("Dest", "destination", {"OpenRowset": "[dw].[FactT]"}, ins=["CityText", "Price", "Bare"],
                       col_map=[("CityText", "CityText", "str"), ("Price", "Price", "numeric"), ("Bare", "Bare", "numeric")]))},
        edges=[("S", "Out", "Convert"), ("Convert", "Out", "Dest")])
    packages = [Package("P", "p.dtsx", {"DWH": Connection("DWH", "OLEDB", "Initial Catalog=DWH;")}, [Task("t", "Flow", "dataflow", "", dataflow=flow)], [])]
    model = next(m for m in Generator(packages, assess(packages), target).run().models if m.folder == "marts")
    sql = "\n".join(body for _name, body in model.ctes)
    assert f"cast(City as {text}) as CityText" in sql and f"cast(Amount as {number}) as Price" in sql
    assert "cast(Amount as DECIMAL(18, 4)) as Bare" in sql  # no precision stated: the default shape, as before


def test_the_project_can_be_rendered_without_a_disk(packages, tmp_path):
    gen = Generator(packages, assess(packages), "duckdb").run()
    files = gen.render()
    assert {"dbt_project.yml", "MIGRATION_NOTES.md", "models/staging/_sources.yml"} <= set(files)
    assert sum(path.endswith(".sql") and path.startswith("models/") for path in files) == len(gen.models) + len(gen.staging)
    model = next(m for m in gen.models if m.name == "fct_gl_balance")
    assert files["models/marts/fct_gl_balance.sql"] == gen.render_model(model) and "-- Status: " in gen.render_model(model)
    assert files == gen.render()  # rendering changes nothing
    gen.write(tmp_path)
    on_disk = {p.relative_to(tmp_path).as_posix(): p.read_bytes().decode("utf-8") for p in tmp_path.rglob("*") if p.is_file()}
    assert {path: text.replace("\r\n", "\n") for path, text in on_disk.items()} == files  # write adds nothing and leaves nothing out

import socket
import ssl
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from modernizer import crypto, ssisexpr
from modernizer.assess import assess
from modernizer.dbtgen import Generator
from modernizer.dtsx import parse_folder

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "ssis"


@pytest.fixture(scope="module")
def estate():
    pk = parse_folder(SAMPLES)
    return pk, assess(pk)


def test_parser_reads_every_package(estate):
    pk, _ = estate
    by = {p.name: p for p in pk}
    assert set(by) == {"Load_Dim_Customer", "Load_Dim_Product", "Load_Fact_Sales", "Load_Finance_GL", "Master_Nightly"}
    fact = by["Load_Fact_Sales"]
    kinds = sorted(c.kind for t in fact.tasks if t.dataflow for c in t.dataflow.components.values())
    assert kinds.count("lookup") == 2 and "split" in kinds and "file_destination" in kinds
    assert any(t.container == "For each price list file" for t in fact.tasks)  # nested task found
    assert next(t for t in fact.tasks if t.kind == "sql").connection == "DWH"  # GUID resolved to name
    assert next(t for t in by["Load_Finance_GL"].tasks if t.kind == "script_task").script_lines > 60


def test_waves_follow_table_dependencies(estate):
    _, r = estate
    assert r["orchestrators"] == ["Master_Nightly"]
    assert "Load_Fact_Sales" in r["waves"][1] and "Load_Dim_Customer" in r["waves"][0]
    pkg = {p["package"]: p for p in r["packages"]}
    assert pkg["Load_Fact_Sales"]["depends_on"] == ["Load_Dim_Customer", "Load_Dim_Product"]
    assert pkg["Load_Finance_GL"]["band"] == "complex"


def test_the_estimate_sits_inside_its_range_and_below_a_manual_rewrite(estate):
    t = estate[1]["totals"]
    assert t["hours_low"] < t["hours"] < t["hours_high"] < t["manual_baseline_hours"]


def test_manual_hotspots_are_the_custom_code(estate):
    kinds = {h["kind"] for h in estate[1]["hotspots"]}
    assert kinds == {"script_task", "script_component", "sql_exec_proc", "sql_update"}


def test_lineage_crosses_systems(estate):
    edges = {(e["src"], e["dst"]) for e in estate[1]["edges"]}
    assert ("ERP.dbo.Customer", "DWH.stg.Customer") in edges
    assert ("DWH.dw.DimCustomer", "DWH.dw.FactSales") in edges
    assert ("DWH.dw.FactSales", "DWH.mart.SalesDaily") in edges


@pytest.mark.parametrize("dialect", ["fabric", "snowflake", "duckdb", "databricks", "bigquery", "postgres"])
def test_generator_all_dialects(estate, tmp_path, dialect):
    pk, r = estate
    g = Generator(pk, r, dialect).run()
    g.write(tmp_path)
    fct = (tmp_path / "models/marts/fct_sales.sql").read_text()
    assert "{{ ref('dim_customer') }}" in fct and "{{ ref('stg_erp_dbo__order_header') }}" in fct
    stg = (tmp_path / "models/staging/erp_dbo/stg_erp_dbo__order_header.sql").read_text()
    assert "{{ source('erp_dbo', 'OrderHeader') }}" in stg
    assert "zzref" not in "".join(p.read_text() for p in tmp_path.rglob("*.sql"))  # no placeholder leaked
    dim = (tmp_path / "models/marts/dim_product.sql").read_text()
    assert "incremental" in dim and "NOT EXISTS" not in dim.upper().split("WITH FINAL")[1]
    assert (tmp_path / "snapshots/dim_customer_snapshot.sql").exists()
    assert (tmp_path / "tests/assert_no_load_fact_sales_rejects.sql").exists()
    assert "fct_gl_balance__param_1" in g.vars


def test_gap_columns_detected(estate):
    pk, r = estate
    g = Generator(pk, r, "duckdb").run()
    dim = next(m for m in g.models if m.name == "dim_customer")
    assert any("CustomerKey" in c for c in dim.gap_cols) and any("IsCurrent" in c for c in dim.gap_cols)
    gl = next(m for m in g.models if m.name == "fct_gl_balance")
    assert gl.rank == 2  # script component in the path forces manual status


@pytest.mark.parametrize("expr,expected", [
    ('Status == "A" ? 1 : 0', "case when Status = 'A' then 1 else 0 end"),
    ("ISNULL(CustomerKey) || ISNULL(ProductKey)", "(CustomerKey is null) or (ProductKey is null)"),
    ("(DT_I4)(YEAR(d) * 100)", "cast((YEAR(d) * 100) as int)"),
    ('(DT_WSTR,10)Code + "-X"', "cast(Code as varchar(10)) || '-X'"),
])
def test_ssis_expressions(expr, expected):
    sql, ok = ssisexpr.ssis_expr(expr)
    assert ok and sql == expected


def test_unknown_expression_is_flagged_not_guessed():
    _, ok = ssisexpr.ssis_expr('TOKEN(@[User::Path], "\\\\", 2)')
    assert not ok


def test_crypto_static_findings(estate):
    pk, _ = estate
    rows = {r["asset"]: r for r in crypto.from_ssis(pk, {"DWH": {"years": 15}, "SRC_ERP": {"years": 10}})}
    assert rows["FTP_Partner"]["priority"] == "P0" and rows["SRC_CRM"]["exposure"] == "plaintext"
    assert "deprecated driver SQLNCLI11.1" in rows["SRC_ERP"]["findings"]
    assert "Encrypt=Strict" in rows["DWH"]["findings"]
    assert rows["DWH"]["exposure"] == "classical-key-exchange" and rows["DWH"]["priority"] == "P1"
    assert "Load_Fact_Sales" in rows["DWH"]["used_by"]


def _self_signed(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .sign(key, hashes.SHA256()))
    (tmp_path / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "k.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return tmp_path / "c.pem", tmp_path / "k.pem"


def test_live_scan_against_local_tls_server(tmp_path, monkeypatch):
    for v in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(v, raising=False)
    cert, key = _self_signed(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(3):
            try:
                c, _a = srv.accept()
                with ctx.wrap_socket(c, server_side=True) as s:
                    s.recv(1)
            except OSError:  # the client closes the connection as soon as the handshake is done
                continue
    threading.Thread(target=serve, daemon=True).start()
    row = crypto.scan_endpoint({"name": "local", "host": "127.0.0.1", "port": port, "confidential_years": 12})
    assert row["protocol"] == "TLSv1.3" and row["certificate"].startswith("ECDSA-secp256r1")
    # OpenSSL 3.5+ negotiates a hybrid post-quantum group by default, older builds a classical one
    assert row["exposure"] in ("classical-key-exchange", "unknown", "pq-hybrid") and "quantum-vulnerable" in row["findings"]
    files = crypto.scan_files(tmp_path)
    assert files and files[0]["exposure"] == "classical-signature"


def test_plaintext_port_is_not_reported_as_tls():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    row = crypto.scan_endpoint({"host": "127.0.0.1", "port": srv.getsockname()[1]}, timeout=2)
    assert row["protocol"] == "" and "no direct TLS handshake" in row["findings"]


def test_generated_project_follows_the_layering_convention(estate, tmp_path):
    """Names match the layer; only staging models read sources, each exactly one; nothing reads a source table twice over."""
    import re
    pk, r = estate
    g = Generator(pk, r, "duckdb").run()
    g.write(tmp_path)
    files = {p.stem: (p.relative_to(tmp_path / "models").parts[0], p.read_text()) for p in (tmp_path / "models").rglob("*.sql")}
    assert len(files) == len(g.models) + len(g.staging)
    for name, (layer, sql) in files.items():
        sources = re.findall(r"\{\{ source\(", sql)
        if layer == "staging":
            assert re.fullmatch(r"stg_[a-z0-9_]+__[a-z0-9_]+", name) and len(sources) == 1 and "{{ ref(" not in sql
        else:
            assert not sources, name
            assert (layer == "marts" and name.startswith(("dim_", "fct_"))) or (layer == "intermediate" and name.startswith("int_")), name
    assert {m.name for m in g.models} >= {"dim_customer", "dim_product", "fct_sales", "fct_gl_balance", "int_customer", "int_sales_daily"}

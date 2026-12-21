"""Cryptographic dependency inventory for a data platform.

Answers one question per connection: what public-key cryptography protects this
data in transit, and how urgent is it to change given how long the data must
stay confidential? It inventories; it does not migrate anything.

Three evidence sources:
  1. SSIS connection managers (static: what the client is configured to accept)
  2. Live TLS endpoints listed in a YAML file (what the server actually negotiates)
  3. Certificate and SSH public key files in a folder
"""
from __future__ import annotations

import csv
import re
import shutil
import socket
import ssl
import subprocess
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from cryptography.exceptions import UnsupportedAlgorithm

from . import safetext
from .dtsx import Package

PQ_GROUPS = ("MLKEM", "KYBER", "FRODO", "BIKE", "HQC")
PQ_SIGS = ("ML-DSA", "MLDSA", "DILITHIUM", "SLH-DSA", "SPHINCS", "FALCON")

Years = int | float | None  # how long the data must stay confidential; None when nobody said
Lifetimes = dict[str, dict[str, Any]]  # connection name or catalog -> {years, classification}, as read from YAML
Endpoint = dict[str, Any]  # one entry of the endpoints YAML: name, host, port, data, confidential_years, ...


class Row(TypedDict):
    """One line of the inventory, as written to crypto_inventory.csv."""
    asset: str
    evidence: str  # ssis-config | live-scan | file
    kind: str
    endpoint: str
    used_by: str
    data: str
    confidential_years: Years
    protocol: str
    key_exchange: str
    certificate: str
    expires: str
    exposure: str
    priority: str
    findings: str


class Certificate(TypedDict):
    """What describe_cert reads from a certificate."""
    key: str
    sig: str
    expires: str
    pq: bool
    subject: str


def parse_conn_string(cs: str) -> dict[str, str]:
    out = {}
    for part in cs.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def priority(exposure: str, years: Years) -> str:
    """P0 fix now regardless of quantum; P1 plan this year; P2 next; P3 follow vendors."""
    if exposure == "plaintext":
        return "P0"
    if exposure == "not-network":
        return "n/a"
    if exposure in ("classical-key-exchange", "tls-unverified", "unknown"):
        if years is None:
            return "P2?"
        return "P1" if years >= 10 else "P2" if years >= 3 else "P3"
    if exposure == "pq-hybrid":
        return "OK"
    return "P3"


def from_ssis(packages: Iterable[Package], lifetimes: Lifetimes | None = None) -> list[Row]:
    """Static findings from SSIS connection managers. lifetimes: {name_or_catalog: {years, classification}}"""
    lifetimes = lifetimes or {}
    seen: dict[tuple[str, str], Row] = {}
    rows: list[Row] = []
    for p in packages:
        for c in p.connections.values():
            if (c.name, c.connection_string) in seen:
                seen[(c.name, c.connection_string)]["used_by"] += f", {p.name}"
                continue
            kv = parse_conn_string(c.connection_string)
            kind = c.kind.split(":")[0].upper()
            host = kv.get("data source") or kv.get("server") or kv.get("smtpserver") or (c.connection_string if kind == "FTP" else "")
            catalog = kv.get("initial catalog") or kv.get("database") or ""
            life = lifetimes.get(c.name) or lifetimes.get(catalog) or {}
            years = life.get("years")
            findings: list[str] = []
            exposure = "classical-key-exchange"
            if kind in ("FLATFILE", "FILE", "EXCEL", "MULTIFLATFILE"):
                exposure = "not-network"
                findings.append("local or share file: check disk/share encryption and who can read it")
            elif kind == "FTP":
                exposure = "plaintext"
                findings.append("plain FTP: credentials and files cross the network unencrypted; move to SFTP/HTTPS now")
            elif kind == "SMTP":
                if kv.get("enablessl", "false").lower() != "true":
                    exposure = "plaintext"
                    findings.append("SMTP without TLS")
            elif kind in ("OLEDB", "ADO.NET", "ODBC", "ADO"):
                enc = (kv.get("encrypt") or kv.get("use encryption for data") or "").lower()
                trust = (kv.get("trustservercertificate") or kv.get("trust server certificate") or "").lower()
                provider = kv.get("provider", "")
                if enc in ("", "false", "no", "optional"):
                    exposure = "plaintext"
                    findings.append("encryption not requested by the client: traffic is plaintext unless the server forces TLS")
                elif trust in ("true", "yes"):
                    exposure = "tls-unverified"
                    findings.append("server certificate is not validated (TrustServerCertificate): open to interception")
                elif enc == "strict":
                    findings.append("strict encryption (TDS 8.0): TLS 1.3 is possible, which is the prerequisite for hybrid post-quantum key exchange; confirm what the server negotiates")
                else:
                    findings.append("TLS is on, but without Encrypt=Strict SQL Server uses TDS 7.x, which stops at TLS 1.2; hybrid post-quantum key exchange needs TLS 1.3 "
                                    "(Encrypt=Strict, SQL Server 2022 or later, current driver)")
                if re.match(r"(SQLNCLI|SQLOLEDB)", provider, flags=re.I):
                    findings.append(f"deprecated driver {provider}: no TDS 8.0, so no TLS 1.3 and no route to post-quantum key exchange; replace the driver first")
                if "password" in kv or "pwd" in kv:
                    findings.append("password stored in the connection string")
                elif kv.get("user id") or kv.get("uid"):
                    findings.append("SQL login (password supplied by package configuration): check where it is stored")
            else:
                exposure = "unknown"
                findings.append(f"connection type {kind} not analysed")
            row: Row = {
                "asset": c.name, "evidence": "ssis-config", "kind": kind, "endpoint": host, "used_by": p.name,
                "data": life.get("classification", catalog or ""), "confidential_years": years,
                "protocol": "", "key_exchange": "", "certificate": "", "expires": "",
                "exposure": exposure, "priority": priority(exposure, years), "findings": "; ".join(findings),
            }
            seen[(c.name, c.connection_string)] = row
            rows.append(row)
    return rows


def describe_cert(der_or_pem: bytes) -> Certificate:
    from cryptography import x509
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
    cert = x509.load_pem_x509_certificate(der_or_pem) if der_or_pem.lstrip().startswith(b"-----") else x509.load_der_x509_certificate(der_or_pem)
    key = cert.public_key()
    if isinstance(key, rsa.RSAPublicKey):
        kd = f"RSA-{key.key_size}"
    elif isinstance(key, ec.EllipticCurvePublicKey):
        kd = f"ECDSA-{key.curve.name}"
    elif isinstance(key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
        kd = type(key).__name__.replace("PublicKey", "")
    elif isinstance(key, dsa.DSAPublicKey):
        kd = f"DSA-{key.key_size}"
    else:
        kd = type(key).__name__
    try:
        sig = cert.signature_algorithm_oid._name
    except (AttributeError, ValueError, UnsupportedAlgorithm):
        sig = "unknown"
    pq = any(s in (kd + sig).upper().replace("_", "-") for s in PQ_SIGS)
    return {"key": kd, "sig": sig, "expires": cert.not_valid_after_utc.date().isoformat(), "pq": pq,
            "subject": cert.subject.rfc4514_string()}


def scanner_can_see_hybrid() -> tuple[bool, str]:
    """Hybrid ML-KEM groups are only offered by OpenSSL 3.5+. An older scanner cannot tell
    whether a server supports them, so its 'classical' verdict would be meaningless."""
    exe = shutil.which("openssl")
    if not exe:
        return False, "openssl CLI not found"
    try:
        v = subprocess.run([exe, "version"], capture_output=True, timeout=5, check=False).stdout.decode().split()[1]
        major, minor = (int(x) for x in v.split(".")[:2])
        return (major, minor) >= (3, 5), f"OpenSSL {v}"
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):  # not runnable, timed out, or an answer in another format
        return False, "openssl version unknown"


def _openssl_group(host: str, port: int, timeout: float) -> str:
    """Ask the openssl CLI which key-exchange group was negotiated (Python's ssl does not expose it)."""
    exe = shutil.which("openssl")
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, "s_client", "-connect", f"{host}:{port}", "-servername", host, "-brief"],
                           input=b"", capture_output=True, timeout=timeout, check=False)
        txt = (r.stdout + r.stderr).decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"(?:Negotiated TLS1\.3 group|Server Temp Key|Peer Temp Key):\s*([^\n,]+)", txt)
    return m.group(1).strip() if m else ""


def scan_endpoint(ep: Endpoint, timeout: float = 6) -> Row:
    """ep: {name, host, port, data, confidential_years, starttls?}. Direct TLS only."""
    host: str = ep["host"]
    port, years = int(ep.get("port", 443)), ep.get("confidential_years")
    row: Row = {"asset": ep.get("name", host), "evidence": "live-scan", "kind": ep.get("kind", "TLS"), "endpoint": f"{host}:{port}",
           "used_by": ep.get("used_by", ""), "data": ep.get("data", ""), "confidential_years": years,
           "protocol": "", "key_exchange": "", "certificate": "", "expires": "", "exposure": "unknown", "priority": "", "findings": ""}
    if ep.get("protocol_note"):
        row["findings"] = ep["protocol_note"]
        row["priority"] = priority("unknown", years)
        return row
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # inventory only: we want to see what is offered, even if untrusted
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
            row["protocol"] = s.version() or ""
            negotiated = s.cipher()
            cipher = negotiated[0] if negotiated else ""
            der = s.getpeercert(binary_form=True)
    except (OSError, ValueError) as e:  # refused, timed out, not TLS (ssl.SSLError is an OSError), or a host name that is no host name
        row["findings"] = f"no direct TLS handshake ({type(e).__name__}): plaintext service, STARTTLS-style protocol, or unreachable from here"
        row["priority"] = priority("unknown", years)
        return row
    cert: Certificate = describe_cert(der) if der else {"key": "", "sig": "", "expires": "", "pq": False, "subject": ""}
    group = _openssl_group(host, port, timeout)
    row["key_exchange"] = group or (cipher if "ECDHE" in cipher or "DHE" in cipher else "not reported by this scanner")
    row["certificate"] = f"{cert['key']} / {cert['sig']}"
    row["expires"] = cert["expires"]
    findings: list[str] = []
    hybrid = any(g in group.upper() for g in PQ_GROUPS)
    if hybrid:
        row["exposure"] = "pq-hybrid"
        findings.append("hybrid post-quantum key exchange negotiated: recorded traffic is protected")
    else:
        capable, ver = scanner_can_see_hybrid()
        if capable:
            row["exposure"] = "classical-key-exchange"
            findings.append("classical key exchange: traffic recorded today can be decrypted once a capable quantum computer exists")
        else:
            row["exposure"] = "unknown"
            findings.append(f"inconclusive: this scanner ({ver}) cannot offer hybrid post-quantum groups, so the classical group it negotiated "
                            "says nothing about the server; re-run from a machine with OpenSSL 3.5 or newer")
    if row["protocol"] in ("TLSv1", "TLSv1.1", "TLSv1.2"):
        findings.append(f"{row['protocol']}: hybrid post-quantum groups need TLS 1.3, so upgrade the protocol first")
    if not cert["pq"] and cert["key"]:
        findings.append(f"certificate {cert['key']} is quantum-vulnerable for authentication; lower urgency, follow the CA roadmap")
    if cert["expires"] and cert["expires"] < datetime.now(timezone.utc).date().isoformat():
        findings.append("certificate has expired")
    row["priority"] = priority(row["exposure"], years)
    row["findings"] = "; ".join(findings)
    return row


def scan_files(folder: str | Path) -> list[Row]:
    rows: list[Row] = []
    for f in sorted(Path(folder).rglob("*")):
        if f.suffix.lower() in (".pem", ".crt", ".cer"):
            try:
                c = describe_cert(f.read_bytes())
            except (ValueError, TypeError, OSError, UnsupportedAlgorithm) as error:
                # A file that cannot be read is listed with the reason: it may still be a certificate in use.
                rows.append({"asset": f.name, "evidence": "file", "kind": "certificate", "endpoint": "", "used_by": "", "data": "",
                             "confidential_years": None, "protocol": "", "key_exchange": "", "certificate": "", "expires": "",
                             "exposure": "unknown", "priority": "P2?",
                             "findings": f"could not be read as a certificate ({type(error).__name__}): inspect it by hand"})
                continue
            rows.append({"asset": f.name, "evidence": "file", "kind": "certificate", "endpoint": c["subject"], "used_by": "", "data": "",
                         "confidential_years": None, "protocol": "", "key_exchange": "", "certificate": f"{c['key']} / {c['sig']}", "expires": c["expires"],
                         "exposure": "pq-hybrid" if c["pq"] else "classical-signature", "priority": "OK" if c["pq"] else "P3",
                         "findings": "post-quantum signature" if c["pq"] else f"{c['key']} is quantum-vulnerable for authentication and signing; replace when your CA offers ML-DSA"})
        elif f.suffix.lower() == ".pub":
            typ = (f.read_text(errors="replace").split() or ["?"])[0]
            pq = any(x in typ.lower() for x in ("mlkem", "sntrup", "mldsa"))
            rows.append({"asset": f.name, "evidence": "file", "kind": "ssh-key", "endpoint": "", "used_by": "", "data": "", "confidential_years": None,
                         "protocol": "", "key_exchange": "", "certificate": typ, "expires": "", "exposure": "pq-hybrid" if pq else "classical-signature",
                         "priority": "OK" if pq else "P3",
                         "findings": f"{typ} authenticates SFTP/SSH logins and is quantum-vulnerable; session secrecy depends on the server's key-exchange setting (prefer a hybrid mlkem/sntrup kex)"})
    return rows


FIELDS = ["priority", "asset", "kind", "endpoint", "used_by", "data", "confidential_years", "exposure", "protocol", "key_exchange",
          "certificate", "expires", "evidence", "findings"]
ORDER = {"P0": 0, "P1": 1, "P2": 2, "P2?": 3, "P3": 4, "OK": 5, "n/a": 6, "": 7}


def inventory(packages: Iterable[Package] | None = None, lifetimes: Lifetimes | None = None, endpoints: Iterable[Endpoint] | None = None,
              files_dir: str | Path | None = None) -> list[Row]:
    rows: list[Row] = []
    if packages:
        rows += from_ssis(packages, lifetimes)
    for ep in endpoints or []:
        rows.append(scan_endpoint(ep))
    if files_dir and Path(files_dir).exists():
        rows += scan_files(files_dir)
    rows.sort(key=lambda r: (ORDER.get(r["priority"], 9), r["asset"]))
    return rows


def write_csv(rows: Iterable[Row], path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows({key: safetext.csv_cell(value) for key, value in row.items()} for row in rows)

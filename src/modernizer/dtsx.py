"""Parse SSIS .dtsx packages (SSIS 2012+ XML layout) into plain dataclasses."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

DTS = "{www.microsoft.com/SqlServer/Dts}"
SQLTASK = "{www.microsoft.com/sqlserver/dts/tasks/sqltask}"

# componentClassID -> normalised kind
COMPONENT_KINDS = {
    "Microsoft.OLEDBSource": "source",
    "Microsoft.FlatFileSource": "file_source",
    "Microsoft.ExcelSource": "file_source",
    "Microsoft.OLEDBDestination": "destination",
    "Microsoft.FlatFileDestination": "file_destination",
    "Microsoft.ExcelDestination": "file_destination",
    "Microsoft.Lookup": "lookup",
    "Microsoft.DerivedColumn": "derived",
    "Microsoft.ConditionalSplit": "split",
    "Microsoft.Aggregate": "aggregate",
    "Microsoft.Sort": "sort",
    "Microsoft.UnionAll": "union",
    "Microsoft.MergeJoin": "merge_join",
    "Microsoft.Merge": "union",
    "Microsoft.Multicast": "multicast",
    "Microsoft.DataConvert": "convert",
    "Microsoft.RowCount": "rowcount",
    "Microsoft.SCD": "scd",
    "Microsoft.OLEDBCommand": "oledb_command",
}
TASK_KINDS = {
    "Microsoft.Pipeline": "dataflow",
    "Microsoft.ExecuteSQLTask": "sql",
    "Microsoft.ScriptTask": "script_task",
    "Microsoft.ExecutePackageTask": "execute_package",
    "Microsoft.SendMailTask": "send_mail",
    "Microsoft.FtpTask": "ftp",
    "Microsoft.FileSystemTask": "file_system",
    "STOCK:FOREACHLOOP": "foreach",
    "STOCK:FORLOOP": "forloop",
    "STOCK:SEQUENCE": "sequence",
}


@dataclass
class Connection:
    name: str
    kind: str
    connection_string: str
    dtsid: str = ""


@dataclass
class Output:
    name: str
    props: dict
    columns: list  # [(name, dtype, props)]


@dataclass
class Component:
    ref: str
    name: str
    kind: str
    class_id: str
    props: dict
    connection: str | None
    in_cols: list  # [(name, props)]
    outputs: list  # [Output]


@dataclass
class DataFlow:
    components: dict = field(default_factory=dict)  # ref -> Component
    edges: list = field(default_factory=list)  # (from_ref, output_name, to_ref)

    def upstream(self, ref):
        return [(a, o) for a, o, b in self.edges if b == ref]


@dataclass
class Task:
    ref: str
    name: str
    kind: str
    exec_type: str
    sql: str | None = None
    connection: str | None = None
    dataflow: DataFlow | None = None
    child_package: str | None = None
    script_lines: int = 0
    container: str | None = None


@dataclass
class Package:
    name: str
    path: str
    connections: dict
    tasks: list
    constraints: list  # (from_ref, to_ref)


def _props(el):
    out = {}
    node = el.find("properties")
    if node is not None:
        for p in node.findall("property"):
            out[p.get("name")] = (p.text or "").strip()
    return out


def _component(el):
    cls = el.get("componentClassID", "")
    props = _props(el)
    kind = COMPONENT_KINDS.get(cls)
    if kind is None:
        user = props.get("UserComponentTypeName", "")
        if "ScriptComponentHost" in user or "ScriptComponent" in cls:
            kind = "script_component"
        elif "DataReaderSourceAdapter" in user or "ADONETSource" in user:
            kind = "source"
        elif "ADONETDestination" in user:
            kind = "destination"
        else:
            kind = "unknown"
    conn = None
    c = el.find("connections/connection")
    if c is not None:
        m = re.search(r"\[(.+?)\]$", c.get("connectionManagerRefId") or c.get("connectionManagerID") or "")
        conn = m.group(1) if m else None
    in_cols = [(ic.get("cachedName") or ic.get("name") or "", _props(ic)) for ic in el.findall("inputs/input/inputColumns/inputColumn")]
    outputs = []
    for o in el.findall("outputs/output"):
        if o.get("isErrorOut") == "true":
            continue
        cols = [(oc.get("name"), oc.get("dataType", ""), _props(oc)) for oc in o.findall("outputColumns/outputColumn")]
        outputs.append(Output(o.get("name"), _props(o), cols))
    return Component(el.get("refId"), el.get("name"), kind, cls, props, conn, in_cols, outputs)


def _dataflow(pipeline):
    df = DataFlow()
    for c in pipeline.findall("components/component"):
        comp = _component(c)
        df.components[comp.ref] = comp
    for p in pipeline.findall("paths/path"):
        m1 = re.match(r"(.+)\.Outputs\[(.+)\]$", p.get("startId", ""))
        m2 = re.match(r"(.+)\.Inputs\[(.+)\]$", p.get("endId", ""))
        if m1 and m2:
            df.edges.append((m1.group(1), m1.group(2), m2.group(1)))
    return df


def _walk(parent, conn_by_id, tasks, container=None):
    execs = parent.find(f"{DTS}Executables")
    if execs is None:
        return
    for e in execs.findall(f"{DTS}Executable"):
        etype = e.get(f"{DTS}ExecutableType") or e.get(f"{DTS}CreationName") or ""
        kind = TASK_KINDS.get(etype, "other")
        t = Task(e.get(f"{DTS}refId"), e.get(f"{DTS}ObjectName"), kind, etype, container=container)
        od = e.find(f"{DTS}ObjectData")
        if od is not None:
            if kind == "dataflow" and od.find("pipeline") is not None:
                t.dataflow = _dataflow(od.find("pipeline"))
            elif kind == "sql":
                d = od.find(f"{SQLTASK}SqlTaskData")
                if d is not None:
                    t.sql = d.get(f"{SQLTASK}SqlStatementSource")
                    cid = d.get(f"{SQLTASK}Connection", "")
                    t.connection = conn_by_id.get(cid, cid)
            elif kind == "script_task":
                code = "".join(pi.text or "" for pi in od.iter("ProjectItem"))
                t.script_lines = len([ln for ln in code.splitlines() if ln.strip()])
            elif kind == "execute_package":
                pn = od.find("ExecutePackageTask/PackageName")
                t.child_package = (pn.text or "").strip() if pn is not None else None
        tasks.append(t)
        if kind in ("foreach", "forloop", "sequence"):
            _walk(e, conn_by_id, tasks, container=t.name)


def parse_package(path):
    path = Path(path)
    root = ET.parse(path).getroot()
    if root.tag != f"{DTS}Executable":
        raise ValueError(f"{path.name}: not an SSIS 2012+ package (root is {root.tag})")
    conns, by_id = {}, {}
    cms = root.find(f"{DTS}ConnectionManagers")
    for cm in (cms.findall(f"{DTS}ConnectionManager") if cms is not None else []):
        name = cm.get(f"{DTS}ObjectName")
        inner = cm.find(f"{DTS}ObjectData/{DTS}ConnectionManager")
        cs = inner.get(f"{DTS}ConnectionString", "") if inner is not None else ""
        conns[name] = Connection(name, cm.get(f"{DTS}CreationName", ""), cs, cm.get(f"{DTS}DTSID", ""))
        by_id[cm.get(f"{DTS}DTSID", "")] = name
    tasks = []
    _walk(root, by_id, tasks)
    constraints = []
    pcs = root.find(f"{DTS}PrecedenceConstraints")
    for pc in (pcs.findall(f"{DTS}PrecedenceConstraint") if pcs is not None else []):
        constraints.append((pc.get(f"{DTS}From"), pc.get(f"{DTS}To")))
    return Package(root.get(f"{DTS}ObjectName") or path.stem, str(path), conns, tasks, constraints)


def parse_folder(folder):
    pkgs = []
    for p in sorted(Path(folder).rglob("*.dtsx")):
        pkgs.append(parse_package(p))
    return pkgs

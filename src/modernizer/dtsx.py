"""Parse SSIS .dtsx packages (package format 6 and 8, SSIS 2012 and later) into plain dataclasses.

Anything the parser does not understand is kept and labelled (kind "unknown",
"other", "custom_component", "custom_task" or "unreadable_package") so that the
assessment can score it as manual work. Nothing is dropped silently.
"""
from __future__ import annotations

import contextlib
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn, cast

DTS = "{www.microsoft.com/SqlServer/Dts}"
SQLTASK = "{www.microsoft.com/sqlserver/dts/tasks/sqltask}"

# componentClassID -> normalised kind
COMPONENT_KINDS = {
    "Microsoft.OLEDBSource": "source",
    "Microsoft.FlatFileSource": "file_source",
    "Microsoft.ExcelSource": "file_source",
    "Microsoft.OLEDBDestination": "destination",
    "Microsoft.SQLServerDestination": "destination",  # bulk insert into a local SQL Server; the table is in BulkInsertTableName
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
    # seen in real packages (see tests/fixtures/real)
    "Microsoft.Cache": "cache_transform",
    "Microsoft.FuzzyLookup": "fuzzy_lookup",
    "Microsoft.PctSampling": "sampling",
    "Microsoft.TermExtraction": "term_extraction",
    "Microsoft.TermLookup": "term_lookup",
    "Microsoft.PXPipelineDMQuery": "data_mining_query",
    # package format 6 identifies components by GUID
    "{165A526D-D5DE-47FF-96A6-F8274C19826B}": "source",
    "{4ADA7EAA-136C-4215-8098-D7A7C27FC0D1}": "destination",
    "{49928E82-9C4E-49F0-AABE-3812B82707EC}": "derived",
    "{62B1106C-7DB8-4EC8-ADD6-4C664DFFC54A}": "convert",
}
# Fallback for GUID class ids that are not in the table above: the first part
# of the component's contactInfo attribute is its display name.
CONTACT_KINDS = {
    "OLE DB Source": "source",
    "OLE DB Destination": "destination",
    "Flat File Source": "file_source",
    "Flat File Destination": "file_destination",
    "Excel Source": "file_source",
    "Excel Destination": "file_destination",
    "Lookup": "lookup",
    "Derived Column": "derived",
    "Conditional Split": "split",
    "Aggregate": "aggregate",
    "Sort": "sort",
    "Union All": "union",
    "Merge Join": "merge_join",
    "Merge": "union",
    "Multicast": "multicast",
    "Data Conversion": "convert",
    "Row Count": "rowcount",
    "Slowly Changing Dimension": "scd",
    "OLE DB Command": "oledb_command",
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
    # seen in real packages
    "Microsoft.ExpressionTask": "expression_task",
    "Microsoft.ExecuteProcess": "execute_process",
    "Microsoft.DataProfilingTask": "data_profiling",
}
# Package format 6 names stock tasks by their .NET class, for example
# "Microsoft.SqlServer.Dts.Tasks.ExecuteSQLTask.ExecuteSQLTask, Microsoft.SqlServer.SQLTask, Version=...".
TASK_CLASS_KINDS = {
    "ExecuteSQLTask": "sql",
    "ScriptTask": "script_task",
    "ExecutePackageTask": "execute_package",
    "SendMailTask": "send_mail",
    "FtpTask": "ftp",
    "FileSystemTask": "file_system",
    "ExpressionTask": "expression_task",
    "ExecuteProcess": "execute_process",
    "DataProfilingTask": "data_profiling",
}
CONTAINERS = ("foreach", "forloop", "sequence")
MIN_FORMAT = 6

Props = dict[str, str]  # the properties of a component, an output or a column as the package writes them: name -> text
Edge = tuple[str, str, str]  # a path of a data flow: (from_ref, output_name, to_ref)


@dataclass
class Connection:
    name: str
    kind: str
    connection_string: str
    dtsid: str = ""
    scope: str = "package"  # package | project


# Connections by name. The key admits None because a task or a component without a connection is looked up
# as connections.get(None), which finds nothing; no connection is stored under None.
Connections = dict[str | None, Connection]


@dataclass
class Output:
    name: str
    props: Props
    columns: list[tuple[str, str, Props]]  # [(name, dtype, props)]
    disposition: str = ""  # errorRowDisposition: FailComponent | IgnoreFailure | RedirectRow


@dataclass(frozen=True)
class ColumnType:
    """The type of a pipeline column as the package states it."""
    code: str  # SSIS type code: i4, str, wstr, numeric, dbTimeStamp, ...
    length: int = 0  # characters, for str and wstr
    precision: int = 0  # digits, for numeric
    scale: int = 0


# AggregationType of an Aggregate output column. Only "group by" and "sum" occur in the packages this
# tool was tested on; the other codes follow the order of the list in the SSIS designer.
AGGREGATE_FUNCTIONS = {"0": "group by", "1": "count", "2": "count all", "3": "count distinct", "4": "sum", "5": "avg", "6": "min", "7": "max"}


@dataclass(frozen=True)
class Aggregation:
    """One output column of an Aggregate component."""
    output: str
    column: str  # name of the output column
    function: str  # a value of AGGREGATE_FUNCTIONS, or "unknown (<code>)"
    source: str  # name of the input column it reads; "" when it reads none


# Output column properties that name the column an output column is made from.
LINK_PROPERTIES = ("SourceInputColumnLineageID", "InputColumnID", "SortColumnId", "AggregationColumnId", "CustomLineageID")
JOIN_TYPES = {"0": "full outer", "1": "left", "2": "inner"}
DIMENSION_ROLES = {"1": "key", "2": "type1", "3": "type2", "4": "fixed"}  # ColumnType of a slowly changing dimension input column


def _name_in_id(link: str | None) -> str:
    """The column name at the end of a column id such as "...Columns[Amount]"; "" when there is none."""
    hit = re.search(r"Columns\[(.+?)\]\}?$", link or "")
    return hit.group(1) if hit else ""


@dataclass(frozen=True)
class ColumnFacts:
    """What the package states about one input or output column of a component."""
    expression: str = ""  # derived column: the expression, with every column written as its id
    friendly_expression: str = ""  # the same expression with column names
    reference_column: str = ""  # lookup: the reference column whose value the column takes
    links: tuple[str, ...] = ()  # ids of the columns an output column is made from (conversion, sort, merge join, aggregate)
    feeds: str = ""  # union all: id of the output column an input column feeds
    cache_column: str = ""  # cache transform: the cache column an input column fills
    read_write: bool = False  # the component may change the input column in place
    external_column: str = ""  # destination or command: the table column or parameter an input column is written to
    input: str = ""  # name of the input an input column arrives on
    sort_position: int = 0  # place of an input column in the sort key of its input; 0 when it is not part of it

    @property
    def text(self) -> str:
        """The expression as a person reads it."""
        return self.friendly_expression or self.expression


def column_facts(props: Props) -> ColumnFacts:
    """ColumnFacts from the raw properties of an input or output column."""
    return ColumnFacts(
        expression=props.get("Expression") or "",
        friendly_expression=props.get("FriendlyExpression") or "",
        reference_column=props.get("CopyFromReferenceColumn") or "",
        links=tuple(props[p].strip("#{}") for p in LINK_PROPERTIES if props.get(p)),
        feeds=(props.get("OutputColumnLineageID") or "").strip("#{}"),
        cache_column=props.get("CacheColumnName") or "",
        read_write=props.get("usageType") == "readWrite",
        external_column=props.get("externalColumn") or "",
        input=props.get("input") or "",
        sort_position=abs(int(props["sortKeyPosition"])) if re.fullmatch(r"-?\d+", props.get("sortKeyPosition") or "") else 0,
    )


@dataclass(frozen=True)
class Derivation:
    """One column a Derived Column component computes."""
    column: str
    expression: str  # as a person reads it; "" when the package holds none
    replaces: bool  # True: the value is written over the input column of that name


@dataclass(frozen=True)
class Conversion:
    """One column a Data Conversion component adds."""
    output: str
    column: str
    source: str  # name of the input column it converts
    code: str  # SSIS type code it converts to


@dataclass(frozen=True)
class Lookup:
    """What a Lookup component compares and returns."""
    joins: tuple[tuple[str, str], ...]  # ((input column, reference column), ...)
    copies: tuple[tuple[str, str], ...]  # ((output column, reference column), ...) on the match output
    no_match: str  # redirect | ignore | error_output | fail, see lookup_no_match
    cached: bool  # reads a cache connection, not a table or query


@dataclass(frozen=True)
class MergeJoin:
    """What a Merge Join component joins. SSIS joins two sorted inputs on the first columns of their sort keys."""
    join_type: str  # full outer | left | inner; "" when the package holds a code this tool does not know. A left join keeps the left input
    left: str  # name of the left input; "" when the package lists no inputs
    right: str
    keys: tuple[tuple[str, str], ...]  # ((left column, right column), ...); empty when the package does not state the sort keys of both inputs
    columns: tuple[tuple[str, str, str], ...]  # ((output column, "left" or "right", input column), ...); empty unless every output column names its input column
    nulls_match: bool  # a NULL key matches a NULL key


@dataclass(frozen=True)
class DimensionRoles:
    """How a Slowly Changing Dimension component treats its input columns."""
    key: tuple[str, ...]
    type1: tuple[str, ...]  # overwritten
    type2: tuple[str, ...]  # history kept
    fixed: tuple[str, ...]


@dataclass
class Component:
    ref: str
    name: str
    kind: str
    class_id: str
    props: Props
    connection: str | None
    in_cols: list[tuple[str, Props]]  # [(name, props)]
    outputs: list[Output]  # [Output]
    user_type: str = ""  # UserComponentTypeName of a managed component
    col_map: list[tuple[str, str, str]] = field(default_factory=list)  # destinations: [(pipeline column, table column, dtype)]
    in_types: dict[str, str] = field(default_factory=dict)  # input column name -> SSIS data type, when the package records it
    inputs: dict[str | None, list[tuple[str, Props]]] = field(default_factory=dict)  # input name -> [(column name, props)], for components with several inputs
    # Column identities, for column-level lineage. SSIS names every pipeline column by the refId of the
    # output column that produced it; an input column carries that id as its lineageId.
    out_ids: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # output column refId -> (output name, column name, external column name or "")
    in_lineage: list[tuple[str, str, str, Props]] = field(default_factory=list)  # [(input column refId, column name, lineageId, props + usageType, externalColumn)]
    dynamic: str = ""  # why the table or query is only known at run time, if so
    out_types: dict[tuple[str, str], ColumnType] = field(default_factory=dict)  # (output name, column name) -> ColumnType
    aggregations: list[Aggregation] = field(default_factory=list)  # [Aggregation], for an Aggregate component
    error_outputs: list[str] = field(default_factory=list)  # names of the outputs that receive the rows the component failed on

    def stated_type(self, output: str, column: str) -> ColumnType | None:
        """The full type of an output column, or None when the package does not state it."""
        return self.out_types.get((output, column))

    # ---- typed facts. Everything below reads the raw properties, so that no other module has to
    # know an SSIS property name. They are computed on demand: the access mode is applied after parsing.
    @property
    def query(self) -> str:
        """The SQL command the component runs; "" when it reads or writes a table by name."""
        return self.props.get("SqlCommand") or ""

    @property
    def table_name(self) -> str:
        """The table or view the component names, as written in the package; "" when it names none."""
        return self.props.get("OpenRowset") or self.props.get("TableOrViewName") or self.props.get("BulkInsertTableName") or ""

    @property
    def script_lines(self) -> int:
        """Number of non-empty lines of code in a script component."""
        return len([line for line in self.props.get("SourceCode", "").splitlines() if line.strip()])

    @property
    def reads_cache(self) -> bool:
        """A lookup that reads a cache connection, which a Cache Transform fills at run time."""
        return self.kind == "lookup" and str(self.props.get("ConnectionType", "0")) == "1"

    @property
    def reference_table(self) -> str:
        """Fuzzy lookup: the reference table as written in the package; "" when it names none."""
        return self.props.get("ReferenceTableName") or ""

    @property
    def term_reference(self) -> tuple[str, str] | None:
        """Term lookup: (reference table, reference column) as written, or None."""
        table, column = self.props.get("RefTermTable"), self.props.get("RefTermColumn")
        return (table, column) if table and column else None

    @property
    def merge_join(self) -> MergeJoin:
        left, right = cast("list[str]", (list(self.inputs) + ["", ""])[:2])  # the package lists the left input first
        columns = self.input_columns()
        count = _whole(self.props.get("NumKeyColumns"))

        def key_of(side: str) -> list[str]:
            """The first `count` sort key columns of an input, or nothing when they are not all stated."""
            ordered = sorted((facts.sort_position, name) for _ref, name, _lid, facts in columns if facts.input == side and facts.sort_position)[:count]
            return [name for _position, name in ordered] if [position for position, _name in ordered] == list(range(1, count + 1)) else []

        keys = tuple(zip(key_of(left), key_of(right), strict=False)) if left and right and count else ()  # no pairs when one side is not stated
        side_of = {ref: ("left" if facts.input == left else "right", name) for ref, name, _lid, facts in columns if facts.input in (left, right)}
        made = [(name, *side_of.get((column_facts(p).links or ("",))[0], ("", ""))) for o in self.outputs for name, _dt, p in o.columns]
        stated = bool(made) and left != "" and right != "" and all(side for _name, side, _source in made)
        # an absent join type is the SSIS default, inner; a code this tool does not know stays unknown
        return MergeJoin(JOIN_TYPES.get(str(self.props.get("JoinType", "2")), ""), left, right, keys, tuple(made) if stated else (),
                         str(self.props.get("TreatNullsAsEqual", "true")).lower() == "true")

    def facts(self, output: str, column: str) -> ColumnFacts:
        """ColumnFacts of an output column; empty facts when the component has no such column."""
        return next((column_facts(p) for o in self.outputs if o.name == output for n, _dt, p in o.columns if n == column), ColumnFacts())

    def input_columns(self) -> list[tuple[str, str, str, ColumnFacts]]:
        """[(input column refId, column name, lineage id, ColumnFacts)]"""
        return [(ref, name, lid, column_facts(props)) for ref, name, lid, props in self.in_lineage]

    @property
    def derivations(self) -> list[Derivation]:
        """Derived column: every column it adds, then every input column it replaces in place."""
        added = [Derivation(name, column_facts(p).text, False) for o in self.outputs for name, _dt, p in o.columns]
        return added + [Derivation(name, column_facts(p).text, True) for name, p in self.in_cols if column_facts(p).text]

    @property
    def conditions(self) -> list[tuple[str, str]]:
        """Conditional split: [(output name, condition)] for the outputs that have one, in the order SSIS tests them.

        A row leaves through the first output whose condition it meets, so the order is part of the logic.
        Outputs without a stated order keep the order of the package, after the ones that state it.
        """
        stated = [(o, column_facts(o.props).text) for o in self.outputs if column_facts(o.props).text]
        order = {id(o): _whole(o.props.get("EvaluationOrder")) if (o.props.get("EvaluationOrder") or "").isdigit() else len(stated) + i
                 for i, (o, _text) in enumerate(stated)}
        return [(o.name, text) for o, text in sorted(stated, key=lambda pair: order[id(pair[0])])]

    @property
    def removes_duplicates(self) -> bool:
        """Sort: rows with the same sort key are reduced to one."""
        return self.kind == "sort" and str(self.props.get("EliminateDuplicates", "")).lower() == "true"

    @property
    def sort_keys(self) -> list[str]:
        """Sort: the input columns it sorts by, in key order."""
        keyed = [(abs(int(p["NewSortKeyPosition"])), name) for name, p in self.in_cols
                 if re.fullmatch(r"-?[1-9]\d*", str(p.get("NewSortKeyPosition", "")))]
        return [name for _position, name in sorted(keyed)]

    @property
    def conversions(self) -> list[Conversion]:
        """Data conversion: [Conversion], one per output column."""
        return [Conversion(o.name, name, _name_in_id(p.get("SourceInputColumnLineageID")) or name, dt)
                for o in self.outputs for name, dt, p in o.columns]

    def union_mapping(self, input_name: str | None) -> dict[str, str]:
        """Union all: {output column: input column} for the input of that name."""
        return {_name_in_id(p.get("OutputColumnLineageID")): name for name, p in self.inputs.get(input_name, [])
                if _name_in_id(p.get("OutputColumnLineageID"))}

    @property
    def lookup(self) -> Lookup:
        joins = tuple((name, p["JoinToReferenceColumn"]) for name, p in self.in_cols if p.get("JoinToReferenceColumn"))
        copies = tuple((name, p.get("CopyFromReferenceColumn", name)) for o in self.outputs for name, _dt, p in o.columns
                       if "no match" not in (o.name or "").lower())
        return Lookup(joins, copies, lookup_no_match(self), self.reads_cache)

    @property
    def dimension_roles(self) -> DimensionRoles:
        """Slowly changing dimension: the input columns by the role the component gives them."""
        roles: dict[str, list[str]] = {role: [] for role in DIMENSION_ROLES.values()}
        for name, p in self.in_cols:
            role = DIMENSION_ROLES.get(str(p.get("ColumnType", "")))
            if role:
                roles[role].append(name)
        return DimensionRoles(**{role: tuple(names) for role, names in roles.items()})


@dataclass
class DataFlow:
    components: dict[str, Component] = field(default_factory=dict)  # ref -> Component
    edges: list[Edge] = field(default_factory=list)  # (from_ref, output_name, to_ref)
    edge_inputs: dict[Edge, str] = field(default_factory=dict)  # (from_ref, output_name, to_ref) -> name of the input it arrives on
    dangling: list[tuple[str, str]] = field(default_factory=list)  # (start id, end id) of paths that name a component the data flow does not hold

    def upstream(self, ref: str) -> list[tuple[str, str]]:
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
    event: str | None = None  # name of the event handler the task runs in, if any
    sql_source: str = "DirectInput"  # DirectInput | Variable | FileConnection
    prop_expressions: dict[str, str] = field(default_factory=dict)  # property name -> SSIS expression
    note: str = ""
    disabled: bool = False  # the task, or a container it sits in, is disabled: it does not run


@dataclass
class Package:
    name: str
    path: str
    connections: Connections
    tasks: list[Task]
    constraints: list[tuple[str, str]]  # (from_ref, to_ref)
    variables: dict[str, str | None] = field(default_factory=dict)  # "Namespace::Name" -> value, or None when it is an expression
    constraint_expressions: list[tuple[str, str, str]] = field(default_factory=list)  # (from_ref, to_ref, expression)
    format_version: int | None = None

    @property
    def running_tasks(self) -> list[Task]:
        """The tasks that run: everything but disabled tasks and the contents of disabled containers."""
        return [task for task in self.tasks if not task.disabled]


# ElementTree types every attribute as "str | None". Names and ids are attributes SSIS writes on every element
# of that kind, and the dataclasses declare them as str. A file that lacks one is still parsed: the parser puts
# the empty string in its place, so that a str is a str everywhere else.
def _props(el: ET.Element) -> Props:
    out: Props = {}
    node = el.find("properties")
    if node is not None:
        for p in node.findall("property"):
            out[(p.get("name") or "")] = (p.text or "").strip()
    return out


def component_kind(cls: str, user_type: str = "", contact: str = "") -> str:
    """Normalised kind of a data flow component."""
    kind = COMPONENT_KINDS.get(cls)
    if kind:
        return kind
    if "ScriptComponentHost" in user_type or "ScriptComponent" in cls:
        return "script_component"
    if "DataReaderSourceAdapter" in user_type or "ADONETSource" in user_type:
        return "source"
    if "ADONETDestination" in user_type:
        return "destination"
    if "AzBlobSrc" in user_type:  # Azure Feature Pack: files in blob storage
        return "file_source"
    if "AzBlobDest" in user_type:
        return "file_destination"
    if cls == "Microsoft.ManagedComponentHost" or user_type:
        return "custom_component"
    if cls.startswith("{"):
        return CONTACT_KINDS.get(contact.split(";")[0].strip(), "unknown")
    return "unknown"


def lookup_no_match(comp: Component) -> str:
    """What a lookup does with a row that finds no reference row.

    redirect      sent to the no-match output (NoMatchBehavior = 1)
    ignore        continues on the match output with NULLs (error disposition IgnoreFailure)
    error_output  sent to the error output (RedirectRow)
    fail          the component fails (default)
    """
    if str(comp.props.get("NoMatchBehavior", "0")) == "1":
        return "redirect"
    disposition = next((o.disposition for o in comp.outputs if "no match" not in (o.name or "").lower() and o.disposition), "")
    return {"IgnoreFailure": "ignore", "RedirectRow": "error_output"}.get(disposition, "fail")


def task_kind(etype: str) -> str:
    """Normalised kind of a control flow executable."""
    if etype in TASK_KINDS:
        return TASK_KINDS[etype]
    head = etype.split(",")[0].strip()
    if head.startswith("SSIS.Pipeline"):  # "SSIS.Pipeline.3" in package format 6
        return "dataflow"
    if head.startswith("Microsoft."):
        return TASK_CLASS_KINDS.get(head.rsplit(".", 1)[-1], "other")
    if "," in etype:  # assembly-qualified name that is not Microsoft's: third-party or in-house task
        return "custom_task"
    return "other"


def _whole(text: str | None) -> int:
    """An attribute that holds a whole number; 0 when it is absent or not a number."""
    return int(cast(str, text)) if (text or "").isdigit() else 0  # text: only digits pass the test


def _component(el: ET.Element) -> Component:
    cls = el.get("componentClassID", "")
    props = _props(el)
    user = props.get("UserComponentTypeName", "")
    kind = component_kind(cls, user, el.get("contactInfo", ""))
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
        cols = [(oc.get("name") or "", oc.get("dataType", ""), _props(oc)) for oc in o.findall("outputColumns/outputColumn")]
        outputs.append(Output(o.get("name") or "", _props(o), cols, o.get("errorRowDisposition", "")))
    ext = {x.get("refId"): (x.get("name") or "", x.get("dataType", "")) for x in el.findall("inputs/input/externalMetadataColumns/externalMetadataColumn")}
    col_map = []
    for ic in el.findall("inputs/input/inputColumns/inputColumn"):
        target = ext.get(ic.get("externalMetadataColumnId"))
        if target:
            col_map.append((ic.get("cachedName") or ic.get("name") or "", target[0], target[1]))
    in_types = {ic.get("cachedName") or ic.get("name") or "": cast(str, ic.get("cachedDataType")) for ic in el.findall("inputs/input/inputColumns/inputColumn") if ic.get("cachedDataType")}
    inputs = {i.get("name"): [(ic.get("cachedName") or ic.get("name") or "", _props(ic)) for ic in i.findall("inputColumns/inputColumn")] for i in el.findall("inputs/input")}
    out_ids, out_types = {}, {}
    for o in el.findall("outputs/output"):
        if o.get("isErrorOut") == "true":
            continue
        for oc in o.findall("outputColumns/outputColumn"):
            if oc.get("dataType"):
                out_types[(o.get("name") or "", (oc.get("name") or ""))] = ColumnType(oc.get("dataType") or "", *(_whole(oc.get(a)) for a in ("length", "precision", "scale")))
        external = {x.get("refId"): (x.get("name") or "") for x in o.findall("externalMetadataColumns/externalMetadataColumn")}
        for oc in o.findall("outputColumns/outputColumn"):
            out_ids[oc.get("lineageId") or oc.get("refId") or ""] = (o.get("name") or "", (oc.get("name") or ""), external.get(oc.get("externalMetadataColumnId"), ""))
    in_lineage = []
    for i in el.findall("inputs/input"):
        for ic in i.findall("inputColumns/inputColumn"):
            facts = _props(ic)
            facts["usageType"] = ic.get("usageType") or ""  # readWrite: the component may change the column in place
            facts["externalColumn"] = ext.get(ic.get("externalMetadataColumnId"), ("",))[0]  # the table column it is written to
            facts["input"] = i.get("name") or ""
            facts["sortKeyPosition"] = ic.get("cachedSortKeyPosition") or ""  # negative: sorted descending
            in_lineage.append((ic.get("refId") or "", ic.get("cachedName") or ic.get("name") or "", ic.get("lineageId") or "", facts))
    aggregations = []
    if kind == "aggregate":
        input_names = {ref: name for ref, name, _lid, _facts in in_lineage}
        for output in outputs:
            for name, _dt, facts in output.columns:
                link = facts.get("AggregationColumnId", "").strip("#{}")
                by_position = re.search(r"Columns\[(.+?)\]$", link)  # the id ends in the input column's name
                source = input_names.get(link) or (by_position.group(1) if by_position else "")
                code = str(facts.get("AggregationType", "0"))
                aggregations.append(Aggregation(output.name, name, AGGREGATE_FUNCTIONS.get(code, f"unknown ({code})"), source))
    error_outputs = [(o.get("name") or "") for o in el.findall("outputs/output") if o.get("isErrorOut") == "true"]
    return Component(el.get("refId") or "", el.get("name") or "", kind, cls, props, conn, in_cols, outputs, user_type=user.split(",")[0], col_map=col_map,
                     in_types=in_types, inputs=inputs, out_ids=out_ids, in_lineage=in_lineage, out_types=out_types, aggregations=aggregations,
                     error_outputs=error_outputs)


def _dataflow(pipeline: ET.Element) -> DataFlow:
    df = DataFlow()
    for c in pipeline.findall("components/component"):
        comp = _component(c)
        df.components[comp.ref] = comp
    for p in pipeline.findall("paths/path"):
        m1 = re.match(r"(.+)\.Outputs\[(.+)\]$", p.get("startId", ""))
        m2 = re.match(r"(.+)\.Inputs\[(.+)\]$", p.get("endId", ""))
        if m1 and m2 and m1.group(1) in df.components and m2.group(1) in df.components:
            df.edges.append((m1.group(1), m1.group(2), m2.group(1)))
            df.edge_inputs[(m1.group(1), m1.group(2), m2.group(1))] = m2.group(2)
        else:  # kept, so that the assessment can score it: a path is never dropped silently
            df.dangling.append((p.get("startId", ""), p.get("endId", "")))
    return df


def _apply_access_mode(comp: Component, variables: dict[str, str | None]) -> None:
    """Make SqlCommand / OpenRowset reflect the component's AccessMode.

    Packages often keep a stale SqlCommand after the access mode was switched
    to a table, and the other way round. When the table or query comes from a
    variable, use the variable's design-time value if the package has one and
    record that the real value is only known at run time.
    """
    mode = comp.props.get("AccessMode")
    if mode is None or comp.kind not in ("source", "destination"):
        return
    p = comp.props

    def from_variable(prop: str, target: str) -> None:
        var = p.get(prop, "")
        value = variables.get(var)
        p["SqlCommand" if target == "OpenRowset" else "OpenRowset"] = ""
        p[target] = value or ""
        comp.dynamic = (f"{'table' if target == 'OpenRowset' else 'query'} comes from variable {var or '?'} at run time"
                        + ("; its design-time value was used" if value else "; it has no design-time value in the package"))

    table_modes, table_var_modes = (("0",), ("1",)) if comp.kind == "source" else (("0", "3"), ("1", "4"))
    if mode in table_modes:
        p["SqlCommand"] = ""
    elif mode in table_var_modes:
        from_variable("OpenRowsetVariable", "OpenRowset")
    elif mode == "2":
        p["OpenRowset"] = ""
    elif mode == "3" and comp.kind == "source":
        from_variable("SqlCommandVariable", "SqlCommand")


def _is_disabled(executable: ET.Element) -> bool:
    """A disabled executable does not run. Format 8 writes an attribute, format 6 a property element."""
    def yes(text: str | None) -> bool:
        return (text or "").strip().lower() in ("true", "1", "-1")
    return yes(executable.get(f"{DTS}Disabled")) or any(
        p.get(f"{DTS}Name") == "Disabled" and yes(p.text) for p in executable.findall(f"{DTS}Property"))


def _walk(parent: ET.Element, conn_by_id: dict[str, str], tasks: list[Task], container: str | None = None, event: str | None = None,
          disabled: bool = False) -> None:
    """Collect the executables under `parent`, including those inside containers and event handlers."""
    execs = parent.find(f"{DTS}Executables")
    for e in (execs.findall(f"{DTS}Executable") if execs is not None else []):
        etype = e.get(f"{DTS}ExecutableType") or e.get(f"{DTS}CreationName") or ""
        kind = task_kind(etype)
        t = Task(e.get(f"{DTS}refId") or "", e.get(f"{DTS}ObjectName") or "", kind, etype, container=container, event=event,
                 disabled=disabled or _is_disabled(e))
        t.prop_expressions = {(pe.get(f"{DTS}Name") or ""): (pe.text or "").strip() for pe in e.findall(f"{DTS}PropertyExpression")}
        od = e.find(f"{DTS}ObjectData")
        if od is not None:
            if kind == "dataflow" and od.find("pipeline") is not None:
                t.dataflow = _dataflow(cast(ET.Element, od.find("pipeline")))  # found: tested in the line above
            elif kind == "sql":
                d = od.find(f"{SQLTASK}SqlTaskData")
                if d is not None:
                    t.sql = d.get(f"{SQLTASK}SqlStatementSource")
                    t.sql_source = d.get(f"{SQLTASK}SqlStmtSourceType", "DirectInput")
                    cid = d.get(f"{SQLTASK}Connection", "")
                    t.connection = conn_by_id.get(cid, cid)
            elif kind == "script_task":
                code = "".join(pi.text or "" for pi in od.iter("ProjectItem"))
                t.script_lines = len([ln for ln in code.splitlines() if ln.strip()])
            elif kind == "execute_package":
                pn = od.find("ExecutePackageTask/PackageName")
                t.child_package = (pn.text or "").strip() if pn is not None else None
        tasks.append(t)
        if kind in CONTAINERS:
            _walk(e, conn_by_id, tasks, container=t.name, event=event, disabled=t.disabled)
        _walk_handlers(e, conn_by_id, tasks, owner=t.name, disabled=t.disabled)


def _walk_handlers(parent: ET.Element, conn_by_id: dict[str, str], tasks: list[Task], owner: str | None = None, disabled: bool = False) -> None:
    handlers = parent.find(f"{DTS}EventHandlers")
    for h in (handlers.findall(f"{DTS}EventHandler") if handlers is not None else []):
        name = h.get(f"{DTS}EventName") or h.get(f"{DTS}CreationName") or "event"
        _walk(h, conn_by_id, tasks, container=owner, event=name, disabled=disabled)


def _connection(cm: ET.Element, scope: str = "package") -> Connection:
    inner = cm.find(f"{DTS}ObjectData/{DTS}ConnectionManager")
    cs = inner.get(f"{DTS}ConnectionString", "") if inner is not None else ""
    return Connection(cm.get(f"{DTS}ObjectName") or "", cm.get(f"{DTS}CreationName", ""), cs, cm.get(f"{DTS}DTSID", ""), scope)


def _read_xml(path: str | Path) -> ET.Element:
    """Parse an XML file, refusing document type declarations.

    Packages come from outside; a DTD is never part of a .dtsx file and is the
    vehicle for entity-expansion attacks, so its presence is treated as an
    error. The parser itself reports the declaration, whatever the encoding of
    the file: searching the bytes for "<!DOCTYPE" misses UTF-16 without a byte
    order mark.
    """
    data = Path(path).read_bytes()

    def refuse(*_declaration: object) -> NoReturn:
        raise ValueError("document type declarations are not allowed in a package file")

    checker = expat.ParserCreate()
    checker.StartDoctypeDeclHandler = refuse
    checker.EntityDeclHandler = refuse
    with contextlib.suppress(expat.ExpatError):  # not well formed: the parse below reports that
        checker.Parse(data, True)
    return ET.fromstring(data)


def parse_connection_manager(path: str | Path) -> Connection:
    """Parse a project-level connection manager file (.conmgr)."""
    root = _read_xml(path)
    if root.tag != f"{DTS}ConnectionManager":
        raise ValueError(f"{Path(path).name}: not a connection manager file")
    return _connection(root, scope="project")


def parse_package(path: str | Path, project_connections: Connections | None = None) -> Package:
    """Parse one package. project_connections: {name: Connection} shared by the SSIS project."""
    path = Path(path)
    root = _read_xml(path)
    if root.tag != f"{DTS}Executable":
        what = "an encrypted package" if "EncryptedData" in root.tag else f"not an SSIS package (root is {root.tag})"
        raise ValueError(f"{path.name}: {what}")
    version = None
    for p in root.findall(f"{DTS}Property"):
        if p.get(f"{DTS}Name") == "PackageFormatVersion" and (p.text or "").strip().isdigit():
            version = int(cast(str, p.text).strip())  # text: tested in the line above
    if version is not None and version < MIN_FORMAT:
        raise ValueError(f"{path.name}: package format {version} (SSIS 2005/2008) is not supported; upgrade the package first")
    conns: Connections
    conns, by_id = {}, {}
    for c in (project_connections or {}).values():
        conns[c.name] = c
        by_id[c.dtsid] = c.name
    cms = root.find(f"{DTS}ConnectionManagers")
    for cm in (cms.findall(f"{DTS}ConnectionManager") if cms is not None else []):
        c = _connection(cm)
        conns[c.name] = c
        by_id[c.dtsid] = c.name
    variables = {}
    for v in root.iter(f"{DTS}Variable"):
        key = f"{v.get(f'{DTS}Namespace') or 'User'}::{v.get(f'{DTS}ObjectName')}"
        is_expr = (v.get(f"{DTS}EvaluateAsExpression") or "").lower() in ("true", "1", "-1")
        val = v.find(f"{DTS}VariableValue")
        variables[key] = None if is_expr else ((val.text or "").strip() if val is not None else "")
    tasks: list[Task] = []
    _walk(root, by_id, tasks)
    _walk_handlers(root, by_id, tasks)
    for t in tasks:
        if t.dataflow:
            for comp in t.dataflow.components.values():
                _apply_access_mode(comp, variables)
    constraints, constraint_expressions = [], []
    pcs = root.find(f"{DTS}PrecedenceConstraints")
    for pc in (pcs.findall(f"{DTS}PrecedenceConstraint") if pcs is not None else []):
        constraints.append((pc.get(f"{DTS}From") or "", pc.get(f"{DTS}To") or ""))
    for pc in root.iter(f"{DTS}PrecedenceConstraint"):
        if (pc.get(f"{DTS}Expression") or "").strip():
            constraint_expressions.append((pc.get(f"{DTS}From") or "", pc.get(f"{DTS}To") or "", cast(str, pc.get(f"{DTS}Expression")).strip()))
    used = {t.connection for t in tasks if t.connection}
    used |= {c.connection for t in tasks if t.dataflow for c in t.dataflow.components.values() if c.connection}
    conns = {n: c for n, c in conns.items() if c.scope == "package" or n in used}
    return Package(root.get(f"{DTS}ObjectName") or path.stem, str(path), conns, tasks, constraints,
                   variables=variables, constraint_expressions=constraint_expressions, format_version=version)


def unreadable_package(path: str | Path, reason: str) -> Package:
    """Stand-in for a file that could not be parsed, so that it is scored instead of skipped."""
    path = Path(path)
    task = Task(str(path), path.name, "unreadable_package", "", note=reason)
    return Package(path.stem, str(path), {}, [task], [])


def parse_folder(folder: str | Path) -> list[Package]:
    """Parse every .dtsx under `folder`.

    Project connection managers (*.conmgr next to the packages) are attached to
    the packages that use them. A file that cannot be parsed becomes a package
    with a single "unreadable_package" task. Packages that share a name are
    renamed to their path relative to `folder` so that each name is unique.
    """
    folder = Path(folder)
    files = [folder] if folder.is_file() else sorted(folder.rglob("*.dtsx"), key=lambda p: p.as_posix())  # the same order on every operating system
    if folder.is_file():
        folder = folder.parent
    project: dict[Path, Connections] = {}
    pkgs = []
    for p in files:
        if p.parent not in project:
            project[p.parent] = {}
            for cm in sorted(p.parent.glob("*.conmgr")):
                try:
                    c = parse_connection_manager(cm)
                    project[p.parent][c.name] = c
                except (ET.ParseError, ValueError):
                    pass
        try:
            pkgs.append(parse_package(p, project[p.parent]))
        except (ET.ParseError, ValueError, OSError, RecursionError) as e:  # RecursionError: containers nested thousands deep
            pkgs.append(unreadable_package(p, f"{type(e).__name__}: {e}"))
    counts: dict[str, int] = {}
    for pkg in pkgs:
        counts[pkg.name] = counts.get(pkg.name, 0) + 1
    for pkg in pkgs:
        if counts[pkg.name] > 1:
            pkg.name = Path(pkg.path).relative_to(folder).with_suffix("").as_posix()
    return pkgs

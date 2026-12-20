"""Size stored procedures from their source.

An SSIS package only calls a procedure; the logic is in the database. When the
procedure source is available (a database project or a folder of .sql files),
this module takes an inventory of each body so that the assessment can size the
call by what the procedure does instead of a flat guess. It does not translate
procedures.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

CREATE = re.compile(r"create\s+(?:or\s+alter\s+)?proc(?:edure)?\s+((?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+))?)", re.I)
CALL = re.compile(r"^\s*(?:exec|execute)\s+(?:@\w+\s*=\s*)?((?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+))*)", re.I)
PATTERNS = {  # what is counted in a body, after comments and string literals are removed
    # writes to temp tables and table variables are working storage, not data changes
    "insert": r"\binsert\b(?!\s+(?:into\s+)?[#@])",
    "update": r"\bupdate\b(?!\s+statistics)(?!\s+[#@])",
    "delete": r"\bdelete\b(?!\s+(?:from\s+)?[#@])",
    "merge": r"\bmerge\b",
    "select": r"\bselect\b",
    "exec": r"\bexec(?:ute)?\b(?!\s+as\b)",  # not the EXECUTE AS clause
    "cursor": r"\bcursor\b",
    "while": r"\bwhile\b",
    "dynamic_sql": r"\bsp_executesql\b|\bexec(?:ute)?\s*\(",
    "temp_table": r"(?:\binto\s+|\btable\s+)#\w+",
}
POINTS = {"insert": 3, "update": 3, "delete": 1, "merge": 4, "exec": 2, "cursor": 5, "while": 5, "dynamic_sql": 5, "temp_table": 1}


def normalise(name, default_schema="dbo"):
    """'[Integration].[GetLineageKey]' -> 'integration.getlineagekey'."""
    parts = [p.strip().strip("[]") for p in re.split(r"\.(?![^\[]*\])", name) if p.strip()]
    if len(parts) == 1:
        parts = [default_schema] + parts
    return ".".join(parts[-2:]).lower()


def called_procedure(sql):
    """Name of the procedure an EXEC statement calls, normalised, or None."""
    m = CALL.match(sql or "")
    return normalise(m.group(1)) if m else None


@dataclass
class Procedure:
    name: str
    path: str
    lines: int
    counts: dict = field(default_factory=dict)

    @property
    def changes_data(self):
        """True unless the body is a plain query: no data changes, calls, loops, cursors or dynamic SQL."""
        return any(self.counts.get(k) for k in ("insert", "update", "delete", "merge", "exec", "dynamic_sql", "cursor", "while"))

    @property
    def points(self):
        if not self.changes_data:
            return 2.0  # only returns rows: its SELECT can replace the call
        return float(max(2, sum(POINTS[k] * n for k, n in self.counts.items() if k in POINTS)))

    @property
    def summary(self):
        found = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in self.counts.items() if n and k != "select")
        return f"{self.lines} lines; " + (found or f"{self.counts.get('select', 0)} select only")


def _strip(sql):
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", " ", sql)
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def load(folder):
    """{normalised name: Procedure} for every CREATE PROCEDURE found under `folder`."""
    out = {}
    for path in sorted(Path(folder).rglob("*.sql")):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        clean = _strip(text)
        starts = list(CREATE.finditer(clean))
        for i, m in enumerate(starts):
            body = clean[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(clean)]
            counts = {k: len(re.findall(p, body, flags=re.I)) for k, p in PATTERNS.items()}
            counts["exec"] -= len(re.findall(PATTERNS["dynamic_sql"], body, flags=re.I))  # dynamic SQL is counted separately
            lines = len([ln for ln in body.splitlines() if ln.strip()])
            out[normalise(m.group(1))] = Procedure(normalise(m.group(1)), path.name, lines, counts)
    return out

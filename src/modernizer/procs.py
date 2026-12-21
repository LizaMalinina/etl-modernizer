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

CREATE = re.compile(r"(?:create(?:\s+or\s+alter)?|alter)\s+proc(?:edure)?\s+((?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+)){0,2})", re.I)
CALL = re.compile(r"(?:^|;)\s*(?:exec|execute)\s+(?:@\w+\s*=\s*)?((?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+))*)", re.I)
PATTERNS = {  # what is counted in a body, after comments and string literals are removed
    # writes to temp tables and table variables are working storage, not data changes
    "insert": r"\binsert\b(?!\s+(?:into\s+)?[#@])",
    "update": r"\bupdate\b(?!\s+statistics)(?!\s+[#@])",
    "delete": r"\bdelete\b(?!\s+(?:from\s+)?[#@])",
    "merge": r"\bmerge\b",
    "truncate": r"\btruncate\s+table\b(?!\s+[#@])",
    "select_into": r"\binto\s+(?![#@])(?:\[[^\]]+\]|\w+)(?:\s*\.\s*(?:\[[^\]]+\]|\w+))*\s+from\b",
    "drop": r"\bdrop\s+table\b(?!\s+(?:if\s+exists\s+)?[#@])",
    "select": r"\bselect\b",
    "exec": r"\bexec(?:ute)?\b(?!\s+as\b)",  # not the EXECUTE AS clause
    "cursor": r"\bcursor\b",
    "while": r"\bwhile\b",
    "dynamic_sql": r"\bsp_executesql\b|\bexec(?:ute)?\s*\(",
    "temp_table": r"(?:\binto\s+|\btable\s+)#\w+",
}
POINTS = {"insert": 3, "update": 3, "delete": 1, "merge": 4, "truncate": 1, "select_into": 3, "drop": 1, "exec": 2, "cursor": 5, "while": 5, "dynamic_sql": 5, "temp_table": 1}


def normalise(name: str, default_schema: str = "dbo") -> str:
    """'[Integration].[GetLineageKey]' -> 'integration.getlineagekey'."""
    parts = [p.strip().strip("[]") for p in re.split(r"\.(?![^\[]*\])", name) if p.strip()]
    if len(parts) == 1:
        parts = [default_schema] + parts
    return ".".join(parts[-2:]).lower()


def called_procedure(sql: str) -> str | None:
    """Name of the procedure an EXEC statement calls, normalised, or None."""
    m = CALL.search(sql or "")
    return normalise(m.group(1)) if m else None


@dataclass
class Procedure:
    name: str
    path: str
    lines: int
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def changes_data(self) -> bool:
        """True unless the body is a plain query: no data changes, calls, loops, cursors or dynamic SQL."""
        return any(self.counts.get(k) for k in ("insert", "update", "delete", "merge", "truncate", "select_into", "drop", "exec", "dynamic_sql", "cursor", "while"))

    @property
    def points(self) -> float:
        if not self.changes_data:
            return 2.0  # only returns rows: its SELECT can replace the call
        return float(max(2, sum(POINTS[k] * n for k, n in self.counts.items() if k in POINTS)))

    @property
    def summary(self) -> str:
        found = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in self.counts.items() if n and k != "select")
        return f"{self.lines} lines; " + (found or f"{self.counts.get('select', 0)} select only")


def _strip(sql: str) -> str:
    """Blank out string literals and comments in one pass, so that a -- inside a string is not taken for a comment."""
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", lambda m: "''" if m.group().startswith("'") else " ", sql, flags=re.S)


def load(folder: str | Path) -> dict[str, Procedure]:
    """{normalised name: Procedure} for every CREATE PROCEDURE found under `folder`."""
    out = {}
    for path in sorted(Path(folder).rglob("*.sql")):
        raw = path.read_bytes()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig", errors="replace")
        clean = _strip(text)
        starts = list(CREATE.finditer(clean))
        for i, m in enumerate(starts):
            body = clean[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(clean)]
            counts = {k: len(re.findall(p, body, flags=re.I)) for k, p in PATTERNS.items()}
            counts["exec"] -= len(re.findall(PATTERNS["dynamic_sql"], body, flags=re.I))  # dynamic SQL is counted separately
            lines = len([ln for ln in body.splitlines() if ln.strip()])
            out[normalise(m.group(1))] = Procedure(normalise(m.group(1)), path.name, lines, counts)
    return out

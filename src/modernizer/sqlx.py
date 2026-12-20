"""SQL helpers: table extraction, T-SQL transpile with dbt refs, SSIS expression translation."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp


def snake(s):
    s = re.sub(r"[\[\]\"`]", "", s or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").lower()
    return s or "x"


def norm_table(raw, default_schema="dbo"):
    """'[dw].[DimCustomer]' -> 'dw.DimCustomer' (schema.table, original case)."""
    parts = [p.strip('[]"` ') for p in re.split(r"\.(?![^\[]*\])", raw.strip()) if p.strip('[]"` ')]
    if len(parts) == 1:
        return f"{default_schema}.{parts[0]}"
    return ".".join(parts[-2:])


def _tname(t: exp.Table):
    return f"{t.db or 'dbo'}.{t.name}"


def classify(sql):
    """Return [(kind, target_table|None, [source tables], ast|None, raw)] per statement."""
    out = []
    try:
        stmts = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except Exception:
        return [("unparsed", None, [], None, sql)]
    for s in stmts:
        cte_names = {c.alias for c in s.find_all(exp.CTE)}
        tables = [_tname(t) for t in s.find_all(exp.Table) if t.name and t.name not in cte_names]
        if isinstance(s, exp.TruncateTable):
            out.append(("truncate", None, [], s, s.sql("tsql")))
        elif isinstance(s, exp.Delete):
            out.append(("delete", _tname(s.find(exp.Table)), [], s, s.sql("tsql")))
        elif isinstance(s, exp.Insert) and isinstance(s.expression, (exp.Select, exp.Union)):
            tgt = _tname(s.find(exp.Table))
            src = [_tname(t) for t in s.expression.find_all(exp.Table) if t.name not in cte_names]
            out.append(("insert_select", tgt, sorted(set(src) - {tgt}) or src, s, s.sql("tsql")))
        elif isinstance(s, exp.Merge):
            tgt = _tname(s.this.find(exp.Table) if not isinstance(s.this, exp.Table) else s.this)
            src = [_tname(t) for t in s.args["using"].find_all(exp.Table)]
            out.append(("merge", tgt, sorted(set(src)), s, s.sql("tsql")))
        elif isinstance(s, exp.Update):
            out.append(("update", _tname(s.find(exp.Table)), sorted(set(tables[1:])), s, s.sql("tsql")))
        elif isinstance(s, (exp.Execute, exp.Command)):
            out.append(("exec_proc", None, [], s, s.sql("tsql")))
        elif isinstance(s, (exp.Select, exp.Union)):
            out.append(("select", None, sorted(set(tables)), s, s.sql("tsql")))
        else:
            out.append(("other", None, sorted(set(tables)), s, s.sql("tsql")))
    return out


def source_kind(sql):
    """How a data flow source query can be handled: 'query', 'proc' (stored procedure call) or 'unparsed'."""
    if re.match(r"\s*(?:exec|execute)\b", sql or "", flags=re.I):
        return "proc"
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:
        return "unparsed"
    if isinstance(tree, (exp.Execute, exp.Command)):
        return "proc"
    return "query" if isinstance(tree, (exp.Select, exp.Union)) or tree.find(exp.Select) is not None else "unparsed"


def source_tables(sql):
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:
        return []
    ctes = {c.alias for c in tree.find_all(exp.CTE)}
    return sorted({_tname(t) for t in tree.find_all(exp.Table) if t.name and t.name not in ctes})


def to_dbt_sql(select_ast_or_sql, resolver, dialect, param_prefix="ssis"):
    """Transpile a T-SQL SELECT to `dialect`, replacing each table with resolver('schema.table') jinja.

    Returns (sql, notes, params). resolver returns e.g. "{{ ref('x') }}" or "{{ source('a','b') }}".
    SSIS '?' parameters become dbt vars named <param_prefix>__param_<n>.
    """
    notes, params = [], []
    try:
        tree = sqlglot.parse_one(select_ast_or_sql, read="tsql") if isinstance(select_ast_or_sql, str) else select_ast_or_sql.copy()
    except Exception as e:  # keep the original, flag it
        return str(select_ast_or_sql), [f"could not parse SQL ({type(e).__name__}); kept verbatim"], []
    ctes = {c.alias for c in tree.find_all(exp.CTE)}
    mapping = {}
    for t in list(tree.find_all(exp.Table)):
        if not t.name or t.name in ctes:
            continue
        key = f"zzref{len(mapping)}zz"
        mapping[key] = resolver(_tname(t))
        new = exp.Table(this=exp.to_identifier(key))
        alias = t.args.get("alias")
        if alias is not None:
            new.set("alias", alias.copy())
        t.replace(new)
    for ph in list(tree.find_all(exp.Placeholder)):
        var = f"{param_prefix}__param_{len(params) + 1}"
        key = f"zzref{len(mapping)}zz"
        mapping[key] = "{{ var('%s', 'null') }}" % var
        params.append(var)
        ph.replace(exp.column(key))
    if params:
        notes.append(f"SSIS parameter(s) became dbt var(s) {', '.join(params)}: set them or replace with an incremental filter")
    try:
        sql = tree.sql(dialect=dialect, pretty=True)
    except Exception as e:
        sql = tree.sql(dialect="tsql", pretty=True)
        notes.append(f"could not transpile to {dialect} ({type(e).__name__}); left as T-SQL")
    for key, jinja in mapping.items():
        sql = re.sub(rf'["`\[]?{key}["`\]]?', lambda _m, j=jinja: j, sql, flags=re.I)
    return sql, notes, params


def select_columns(tree):
    """Output column names of a SELECT, or None when they cannot be known (select *)."""
    sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if sel is None:
        return None
    names = [e.alias_or_name for e in sel.expressions]
    return None if any(n in ("", "*") for n in names) else names


def columns_by_table(tree):
    """{'schema.table': {column names referenced}} for tables in a query (best effort)."""
    ctes = {c.alias for c in tree.find_all(exp.CTE)}
    tables = [t for t in tree.find_all(exp.Table) if t.name and t.name not in ctes]
    out = {}
    if len({_tname(t) for t in tables}) == 1 and tables:
        out[_tname(tables[0])] = {c.name for c in tree.find_all(exp.Column)}
        return out
    for t in tables:
        alias = t.alias or t.name
        out.setdefault(_tname(t), set()).update(c.name for c in tree.find_all(exp.Column) if c.table == alias)
    return out


def translate_expr(expr, dialect):
    """SSIS expression -> SQL in the target dialect. Returns (sql, confident)."""
    s, ok = ssis_expr(expr)
    try:
        return sqlglot.transpile(s, read="postgres", write=dialect)[0], ok
    except Exception:
        return s, False


# ---------------------------------------------------------------- SSIS expressions
_CASTS = {"DT_I4": "int", "DT_I8": "bigint", "DT_I2": "smallint", "DT_BOOL": "boolean", "DT_R8": "float",
          "DT_DBDATE": "date", "DT_DBTIMESTAMP": "timestamp", "DT_DATE": "timestamp"}


def _split_top(s, sep):
    depth, quote, start, parts = 0, None, 0, []
    for i, ch in enumerate(s):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(s[start:i])
            start = i + 1
    parts.append(s[start:])
    return parts


def ssis_expr(expr):
    """Best-effort SSIS expression -> SQL. Returns (sql, confident)."""
    e = expr.strip()
    confident = True
    q = _split_top(e, "?")
    if len(q) == 2:  # cond ? a : b
        ab = _split_top(q[1], ":")
        if len(ab) == 2:
            c, _ = ssis_expr(q[0])
            a, _ = ssis_expr(ab[0])
            b, _ = ssis_expr(ab[1])
            return f"case when {c} then {a} else {b} end", True
    elif len(q) > 2:
        confident = False
    e = re.sub(r"\(DT_(?:W?STR|NTEXT|TEXT)\s*(?:,\s*\d+)*\)\s*", "cast_str__", e)
    for k, v in _CASTS.items():
        e = re.sub(rf"\({k}\)\s*", f"cast_{v}__", e)
    e = re.sub(r"\(DT_NUMERIC\s*,\s*(\d+)\s*,\s*(\d+)\)\s*", r"cast_numeric_\1_\2__", e)
    if "(DT_" in e:
        confident = False
    e = re.sub(r"ISNULL\(([^()]+)\)", r"(\1 is null)", e, flags=re.I)
    e = e.replace("==", "=").replace("!=", "<>").replace("&&", " and ").replace("||", " or ")
    e = re.sub(r'"((?:[^"\\]|\\.)*)"', lambda m: "'" + m.group(1).replace("'", "''") + "'", e)
    e = re.sub(r"\[([A-Za-z_][\w ]*)\]", r"\1", e)
    e = re.sub(r"\bGETDATE\(\)", "current_timestamp", e, flags=re.I)
    if re.search(r"'\s*\+|\+\s*'", e) or re.search(r"\b(TRIM|UPPER|LOWER|SUBSTRING)\([^)]*\)\s*\+", e, flags=re.I):
        e = e.replace("+", "||")  # string concatenation
    # apply cast markers: cast_x__<operand>
    def _cast(m):
        typ = m.group(1).replace("str", "varchar")
        typ = re.sub(r"numeric_(\d+)_(\d+)", r"numeric(\1,\2)", typ)
        return f"cast({m.group(2)} as {typ})"
    prev = None
    while prev != e:
        prev = e
        e = re.sub(r"cast_([a-z0-9_]+?)__(\((?:[^()]|\([^()]*\))*\)|[\w.]+(?:\((?:[^()]|\([^()]*\))*\))?)", _cast, e)
    if "cast_" in e and "__" in e:
        confident = False
    if re.search(r"@\[|\bTOKEN\(|\bFINDSTRING\(|\bDATEPART\(", e, flags=re.I):
        confident = False
    return re.sub(r"\s+", " ", e).strip(), confident

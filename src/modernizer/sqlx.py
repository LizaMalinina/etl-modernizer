"""SQL helpers: table extraction, T-SQL transpile with dbt refs, SSIS expression translation."""
from __future__ import annotations

import re
from typing import NamedTuple

import sqlglot
from sqlglot import exp


def snake(s):
    s = re.sub(r"[\[\]\"`]", "", s or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").lower()
    return s or "x"


RESERVED = frozenset("""all alter and as asc between by case check column constraint create current_date current_time
    current_timestamp default delete desc distinct drop else end exists foreign from full grant group having in index inner insert
    into is join key left like limit not null on or order outer primary references right select set table then to top union unique
    update user values when where with""".split())


def is_plain_identifier(name):
    """True when a name can be written without quotes: letters, digits, underscore, and not a reserved word."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or "") or name.lower() in RESERVED:
        return False
    try:
        tree = sqlglot.parse_one(f"select {name} from t")
    except Exception:
        return False
    first = tree.expressions[0] if isinstance(tree, exp.Select) and tree.expressions else None
    return isinstance(first, exp.Column) and first.name.lower() == name.lower() and not first.table and tree.find(exp.From) is not None


def render_type(sql_type, dialect):
    """A generic type name ('varchar(50)', 'boolean', 'timestamp') as the target dialect writes it."""
    try:
        dt = exp.DataType.build(sql_type, dialect="postgres")
    except Exception:
        return sql_type
    if dialect in ("tsql", "fabric") and dt.is_type(*exp.DataType.TEXT_TYPES) and not dt.expressions:
        return "VARCHAR(MAX)"  # a bare varchar is 30 characters in a T-SQL cast
    return dt.sql(dialect=dialect)


class TableId(NamedTuple):
    """A table as catalog.schema.table.

    Everywhere outside this class a table is that string: it is a dictionary key and
    it is what the reports show. The string is split from the right, so a catalog
    may contain dots; a schema or table name that contains a dot is not supported.
    """
    catalog: str
    schema: str
    name: str

    def __str__(self):
        return f"{self.catalog}.{self.schema}.{self.name}"

    @property
    def in_catalog(self):
        """schema.table: the name inside its catalog."""
        return f"{self.schema}.{self.name}"

    @classmethod
    def parse(cls, text):
        catalog, schema, name = text.rsplit(".", 2)
        return cls(catalog, schema, name)


def table_id(default_catalog, name):
    """The id of a table named in SQL or in a component property.

    `name` is schema.table, or catalog.schema.table when the catalog was written
    out: that catalog wins over the connection's.
    """
    return name if name.count(".") >= 2 else f"{default_catalog}.{name}"


def _name_parts(raw):
    return [p.strip('[]"` ') for p in re.split(r"\.(?![^\[]*\])", raw.strip()) if p.strip('[]"` ')]


def norm_table(raw, default_schema="dbo"):
    """'[dw].[DimCustomer]' -> 'dw.DimCustomer' (schema.table, original case)."""
    parts = _name_parts(raw)
    if len(parts) == 1:
        return f"{default_schema}.{parts[0]}"
    return ".".join(parts[-2:])


def written_name(raw, default_schema="dbo"):
    """Like norm_table, but keeps the catalog when the name has one: '[Other].[dbo].[T]' -> 'Other.dbo.T'."""
    parts = _name_parts(raw)
    return ".".join(parts[-3:]) if len(parts) >= 3 else norm_table(raw, default_schema)


def _is_temp(t: exp.Table):
    """#temp tables and @table variables: working storage of a batch, never a source."""
    return t.name.startswith(("#", "@")) or t.sql("tsql").lstrip("[").startswith(("#", "@"))


def _tname(t: exp.Table):
    """schema.table, or catalog.schema.table when the SQL names the catalog."""
    return f"{t.catalog}.{t.db or 'dbo'}.{t.name}" if t.catalog else f"{t.db or 'dbo'}.{t.name}"


INSERT_EXEC = re.compile(r"^\s*insert\s+(?:into\s+)?(?P<table>[^\s(]+)\s*(?:\((?P<columns>[^)]*)\))?\s*exec(?:ute)?\s+(?P<procedure>[^\s(;]+)", re.I)


def insert_exec(sql):
    """(target table, [column names], procedure) of an INSERT ... EXEC statement, or None."""
    m = INSERT_EXEC.match(sql or "")
    if not m:
        return None
    columns = [c.strip().strip('[]"` ') for c in (m.group("columns") or "").split(",") if c.strip()]
    return written_name(m.group("table")), columns, m.group("procedure")


def _update_target(statement):
    """The table an UPDATE changes. `update t set ... from dw.T as t` names the alias, not the table."""
    target = statement.this
    if isinstance(target, exp.Table) and not target.db:
        for table in statement.find_all(exp.Table):
            if table is not target and table.alias and table.alias.lower() == target.name.lower():
                return table
    return target


def classify(sql):
    """Return [(kind, target_table|None, [source tables], ast|None, raw)] per statement."""
    out = []
    try:
        stmts = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except Exception:
        loaded = insert_exec(sql)  # the parser does not read INSERT ... EXEC
        if loaded and ";" not in sql.strip().rstrip(";"):
            return [("insert_exec", loaded[0], [], None, sql)]
        return [("unparsed", None, [], None, sql)]
    for s in stmts:
        cte_names = {c.alias for c in s.find_all(exp.CTE)}
        tables = [_tname(t) for t in s.find_all(exp.Table) if t.name and t.name not in cte_names and not _is_temp(t)]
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
            tgt = _tname(_update_target(s))
            alias = s.this.name if isinstance(s.this, exp.Table) and not s.this.db else ""
            out.append(("update", tgt, sorted(set(tables) - {tgt, f"dbo.{alias}"}), s, s.sql("tsql")))
        elif isinstance(s, (exp.Execute, exp.Command)):
            out.append(("exec_proc", None, [], s, s.sql("tsql")))
        elif isinstance(s, exp.Select) and s.args.get("into") is not None and not _is_temp(s.args["into"].this):
            tgt = _tname(s.args["into"].this)  # SELECT ... INTO creates and fills a table, like INSERT ... SELECT
            out.append(("select_into", tgt, sorted(set(tables) - {tgt}), s, s.sql("tsql")))
        elif isinstance(s, (exp.Select, exp.Union)):
            out.append(("select", None, sorted(set(tables)), s, s.sql("tsql")))
        else:
            out.append(("other", None, sorted(set(tables)), s, s.sql("tsql")))
    return out


def source_kind(sql):
    """How a data flow source query can be handled: 'query', 'proc' (stored procedure call) or 'unparsed'."""
    if re.search(r"(?:^|;)\s*(?:exec|execute)\b", sql or "", flags=re.I):
        return "proc"  # also "SET NOCOUNT ON; EXEC dbo.p ?"
    try:
        statements = [s for s in sqlglot.parse(sql, read="tsql") if s is not None]
    except Exception:
        return "unparsed"
    if len(statements) != 1:
        return "unparsed"  # a batch (DECLARE ...; SELECT ...) cannot sit inside a model as it is
    tree = statements[0]
    if isinstance(tree, (exp.Execute, exp.Command)):
        return "proc"
    return "query" if isinstance(tree, (exp.Select, exp.Union)) or tree.find(exp.Select) is not None else "unparsed"


def source_tables(sql):
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except Exception:
        return []
    ctes = {c.alias for c in tree.find_all(exp.CTE)}
    return sorted({_tname(t) for t in tree.find_all(exp.Table) if t.name and t.name not in ctes and not _is_temp(t)})


_TEXT_FUNCS = (exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.Left, exp.Right, exp.Concat, exp.DPipe)


def _is_text(e):
    """True when a T-SQL expression is evidently a string."""
    if isinstance(e, exp.Literal):
        return e.is_string
    if isinstance(e, exp.National):  # N'...'
        return True
    if isinstance(e, exp.Paren):
        return _is_text(e.this)
    if isinstance(e, (exp.Cast, exp.TryCast)):
        return e.to.is_type(*exp.DataType.TEXT_TYPES)
    if isinstance(e, exp.Add):
        return _is_text(e.left) or _is_text(e.right)
    if isinstance(e, exp.Coalesce):
        return any(_is_text(x) for x in [e.this, *e.expressions])
    return isinstance(e, _TEXT_FUNCS)


def _is_number(e):
    if isinstance(e, exp.Paren):
        return _is_number(e.this)
    return (isinstance(e, exp.Literal) and not e.is_string) or isinstance(e, (exp.Mul, exp.Div, exp.Sub, exp.Neg, exp.Count, exp.Sum, exp.Avg))


def fix_string_plus(tree):
    """T-SQL uses + for string concatenation; other dialects need ||.

    A chain of + that contains an evident string becomes ||. Returns the number of
    + operators left between operands whose type cannot be told from the SQL.
    """
    def convert(node):
        if isinstance(node, exp.Paren):
            convert(node.this)
        elif isinstance(node, exp.Add):
            left, right = node.left, node.right
            node.replace(exp.DPipe(this=left, expression=right))
            convert(left)
            convert(right)

    unknown = 0
    for add in list(tree.find_all(exp.Add)):
        if add.parent is None and add is not tree:
            continue  # already replaced as part of a chain
        outer = add.parent
        while isinstance(outer, exp.Paren):
            outer = outer.parent
        cast_to_text = isinstance(outer, (exp.Cast, exp.TryCast)) and outer.to.is_type(*exp.DataType.TEXT_TYPES)
        if _is_text(add) or cast_to_text:
            convert(add)
        elif not (_is_number(add.left) or _is_number(add.right)):
            unknown += 1
    return unknown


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
        if _is_temp(t):
            notes.append(f"could not transpile: temporary table {t.sql('tsql')} has no place in a model")
            continue
        if t.this is not None and not isinstance(t.this, exp.Identifier):
            notes.append(f"could not transpile: {t.sql('tsql')[:60]} is a table-valued function or expression, not a table")
            continue
        key = f"zzref{len(mapping)}zz"
        mapping[key] = resolver(_tname(t))
        new = t.copy()  # keeps PIVOT, TABLESAMPLE, hints and the alias
        new.set("this", exp.to_identifier(key))
        new.set("db", None)
        new.set("catalog", None)
        if new.args.get("alias") is None:
            # keep the table's own name as alias, so that columns written as Table.Column still resolve
            new.set("alias", exp.TableAlias(this=exp.to_identifier(t.name)))
        t.replace(new)
    for ph in list(tree.find_all(exp.Placeholder)):
        var = f"{param_prefix}__param_{len(params) + 1}"
        key = f"zzref{len(mapping)}zz"
        mapping[key] = "{{ var('%s', 'null') }}" % var
        params.append(var)
        ph.replace(exp.column(key))
    if params:
        notes.append(f"SSIS parameter(s) became dbt var(s) {', '.join(params)}: set them or replace with an incremental filter")
    if dialect not in ("tsql", "fabric"):
        unknown = fix_string_plus(tree)
        if unknown:
            notes.append(f"{unknown} '+' between columns of unknown type kept as addition: use || if they are text")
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
    """{table name as written (see table_id): {column names referenced}} for tables in a query (best effort)."""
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
    sql, ok, _reasons = translate_expr_ex(expr, dialect)
    return sql, ok


def translate_expr_ex(expr, dialect):
    """As translate_expr, plus the reasons why the result is not confident."""
    sql, reasons, variables = _ExprParser(expr).translate()
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
        if dialect in ("tsql", "fabric"):
            tree, extra = _for_tsql(tree)
            reasons = reasons + [r for r in extra if r not in reasons]
        sql = tree.sql(dialect=dialect)
    except Exception:
        reasons = reasons + [f"could not be rewritten for {dialect}"]
    for token, name in variables.items():
        sql = re.sub(token, lambda _m, n=name: "{{ var('%s', 'null') }}" % n, sql, flags=re.I)
    return sql, not reasons, reasons


def _interval_parts(node):
    """(amount as text, unit) of an INTERVAL literal, or None."""
    if not isinstance(node, exp.Interval):
        return None
    text = node.this.name if node.this is not None else ""
    unit = node.unit.name if node.args.get("unit") is not None else ""
    m = re.fullmatch(r"(-?\d+)\s*([A-Za-z]*)", text.strip())
    if not m or not (unit or m.group(2)):
        return None
    return m.group(1), (unit or m.group(2)).upper()


def _for_tsql(tree):
    """Rewrite what T-SQL cannot say as written. Returns (tree, reasons it is still not safe)."""
    reasons = []

    def fix(node):
        if isinstance(node, exp.Add):
            parts = _interval_parts(node.expression)
            if parts:  # d + interval '5 day' -> DATEADD(DAY, 5, d)
                return exp.DateAdd(this=node.this, expression=exp.Literal.number(parts[0]), unit=exp.var(parts[1]))
            mul = node.expression
            if isinstance(mul, exp.Mul) and _interval_parts(mul.expression):  # d + (n) * interval '1 day'
                return exp.DateAdd(this=node.this, expression=mul.this, unit=exp.var(_interval_parts(mul.expression)[1]))
        if isinstance(node, (exp.Cast, exp.TryCast)) and node.to.is_type(*exp.DataType.TEXT_TYPES) and not node.to.expressions:
            node.set("to", exp.DataType.build("VARCHAR(MAX)", dialect="tsql"))
        return node

    tree = tree.transform(fix)
    if tree.find(exp.Boolean) is not None:
        reasons.append("TRUE / FALSE as a value: T-SQL has no boolean values, use 1 / 0 or a bit")
    if tree.find(exp.Interval) is not None:
        reasons.append("interval arithmetic that could not be turned into DATEADD")
    return tree, reasons


def ssis_expr(expr):
    """SSIS expression -> generic, PostgreSQL-flavoured SQL, before any target dialect is applied. Returns (sql, confident)."""
    sql, reasons, variables = _ExprParser(expr).translate()
    for token, name in variables.items():
        sql = sql.replace(token, "{{ var('%s', 'null') }}" % name)
    return sql, not reasons


# ---------------------------------------------------------------- SSIS expressions
# The translator is a small recursive-descent parser. It is confident only when
# every function, cast and operator in the expression has a mapping that was
# checked, and no value comes from outside the row (variables). Everything else
# is still translated as far as possible, and flagged with the reason.

_CAST_TYPES = {  # SSIS type -> (SQL type, kind)
    "DT_I1": ("smallint", "num"), "DT_I2": ("smallint", "num"), "DT_I4": ("int", "num"), "DT_I8": ("bigint", "num"),
    "DT_UI1": ("smallint", "num"), "DT_UI2": ("int", "num"), "DT_UI4": ("bigint", "num"),
    "DT_R4": ("real", "num"), "DT_R8": ("float", "num"), "DT_CY": ("numeric(19,4)", "num"),
    "DT_BOOL": ("boolean", "bool"), "DT_DBDATE": ("date", "date"), "DT_DATE": ("timestamp", "date"),
    "DT_DBTIMESTAMP": ("timestamp", "date"), "DT_DBTIMESTAMP2": ("timestamp", "date"),
    "DT_STR": ("varchar", "str"), "DT_WSTR": ("varchar", "str"), "DT_TEXT": ("varchar", "str"), "DT_NTEXT": ("varchar", "str"),
}
_SAME_NAME = {  # functions that keep their name and meaning in SQL -> result kind
    "UPPER": "str", "LOWER": "str", "TRIM": "str", "LTRIM": "str", "RTRIM": "str", "REPLACE": "str",
    "ABS": "num", "ROUND": "num", "CEILING": "num", "FLOOR": "num", "YEAR": "num", "MONTH": "num", "DAY": "num",
}
_DATEPARTS = {"yy": "year", "yyyy": "year", "year": "year", "qq": "quarter", "q": "quarter", "quarter": "quarter",
              "mm": "month", "m": "month", "month": "month", "dd": "day", "d": "day", "day": "day",
              "wk": "week", "ww": "week", "week": "week", "hh": "hour", "hour": "hour",
              "mi": "minute", "n": "minute", "minute": "minute", "ss": "second", "s": "second", "second": "second"}
_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<str>"(?:[^"\\]|\\.)*")
  | (?P<var>@\[[^\]]*\]|@[A-Za-z_][\w:]*)
  | (?P<lineage>\#\{[^}]*\})
  | (?P<brk>\[[^\]]+\])
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[LlFfUu]*)
  | (?P<id>[A-Za-z_][\w$]*)
  | (?P<op>\|\||&&|==|!=|<=|>=|<<|>>|[-+*/%<>!~&|^?:(),])
""", re.X)
_BINARY = [  # lowest to highest precedence: (operators, SQL operator or None when it has no safe mapping)
    ({"||": "or"}), ({"&&": "and"}), ({"|": None}), ({"^": None}), ({"&": None}),
    ({"==": "=", "!=": "<>"}), ({"<": "<", ">": ">", "<=": "<=", ">=": ">="}), ({"<<": None, ">>": None}),
    ({"+": "+", "-": "-"}), ({"*": "*", "/": "/", "%": "%"}),
]


class _ExprParser:
    def __init__(self, text):
        self.text = (text or "").strip()
        self.toks, self.i, self.reasons, self.variables = [], 0, [], {}
        pos = 0
        while pos < len(self.text):
            m = _TOKEN.match(self.text, pos)
            if not m:
                self.toks = None
                self.bad = self.text[pos:pos + 12]
                return
            pos = m.end()
            if m.lastgroup != "ws":
                self.toks.append((m.lastgroup, m.group()))

    def flag(self, reason):
        if reason not in self.reasons:
            self.reasons.append(reason)

    def translate(self):
        """Returns (sql, reasons, {placeholder: dbt var name})."""
        if self.toks is None:
            return self.text, [f"could not be read near '{self.bad}'"], {}
        try:
            sql, _kind = self.ternary()
            if self.i < len(self.toks):
                raise ValueError(f"unexpected '{self.toks[self.i][1]}'")
        except (ValueError, IndexError) as e:
            return self.text, [f"could not be parsed: {e}" if isinstance(e, ValueError) else "could not be parsed: unexpected end"], {}
        return sql, self.reasons, self.variables

    # ---- token helpers
    def peek(self, value=None):
        if self.i >= len(self.toks):
            return None
        kind, text = self.toks[self.i]
        return (kind, text) if value is None or (kind == "op" and text == value) else None

    def take(self, value=None):
        tok = self.peek(value)
        if tok is None:
            raise ValueError(f"expected '{value}'" if value else "unexpected end")
        self.i += 1
        return tok

    # ---- grammar
    def ternary(self):
        cond, kind = self.binary(0)
        if self.peek("?"):
            self.take("?")
            a, ka = self.ternary()
            self.take(":")
            b, kb = self.ternary()
            return f"case when {cond} then {a} else {b} end", ka or kb
        return cond, kind

    def binary(self, level):
        if level == len(_BINARY):
            return self.unary()
        ops = _BINARY[level]
        left, kind = self.binary(level + 1)
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ops:
            op = self.take()[1]
            right, rkind = self.binary(level + 1)
            sql_op = ops[op]
            if sql_op is None:
                self.flag(f"bitwise operator {op} has no verified translation")
                sql_op, kind = op, "num"
            elif op == "+":
                if "str" in (kind, rkind):
                    sql_op, kind = "||", "str"
                elif kind is None and rkind is None:
                    self.flag("'+' between two values of unknown type: addition assumed, use || if they are text")
                else:
                    kind = kind or rkind
            elif op in ("||", "&&", "==", "!=", "<", ">", "<=", ">="):
                kind = "bool"
            else:
                if op == "/" and not re.search(r"\d\.\d|numeric\(|as (real|float)", f"{left} {right}"):
                    self.flag("'/' between whole numbers drops the remainder in SSIS but not on every target: confirm the operand types")
                kind = "num"
            left = f"{left} {sql_op} {right}"
        return left, kind

    def unary(self):
        tok = self.peek()
        if tok is None:
            raise ValueError("unexpected end")
        kind, text = tok
        if kind == "op" and text == "-":
            self.take()
            operand, k = self.unary()
            return (f"-({operand})" if operand.startswith("-") else f"-{operand}"), k or "num"
        if kind == "op" and text == "!":
            self.take()
            operand, _k = self.unary()
            return f"not {operand}", "bool"
        if kind == "op" and text == "~":
            self.take()
            operand, _k = self.unary()
            self.flag("bitwise operator ~ has no verified translation")
            return f"~{operand}", "num"
        if kind == "op" and text == "(" and self.i + 1 < len(self.toks) and self.toks[self.i + 1][1].upper().startswith("DT_"):
            return self.cast()
        return self.primary()

    def cast(self):
        self.take("(")
        name = self.take()[1].upper()
        args = []
        while self.peek(","):
            self.take(",")
            args.append(self.take()[1])
        self.take(")")
        operand, _k = self.unary()
        if name in ("DT_NUMERIC", "DT_DECIMAL") and args:
            precision, scale = (args + ["0"])[:2] if name == "DT_NUMERIC" else ("38", args[0])
            return f"cast({operand} as numeric({precision},{scale}))", "num"
        if name not in _CAST_TYPES:
            self.flag(f"cast to {name} has no verified translation")
            return f"cast({operand} as varchar)", None
        sql_type, kind = _CAST_TYPES[name]
        if name in ("DT_STR", "DT_WSTR") and args and args[0].isdigit():
            sql_type = f"varchar({args[0]})"  # the cast truncates to this length in SSIS
        return f"cast({operand} as {sql_type})", kind

    def primary(self):
        kind, text = self.take()
        if kind == "num":
            return re.sub(r"[LlFfUu]+$", "", text), "num"
        if kind == "str":
            body = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), text[1:-1])
            return "'" + body.replace("'", "''") + "'", "str"
        if kind == "var":
            name = text[2:-1] if text.startswith("@[") else text[1:]
            var = snake(name.replace("::", "_").replace("$", ""))
            token = f"zzvar{len(self.variables)}zz"
            self.variables[token] = var
            self.flag(f"uses SSIS variable {name}: set dbt var '{var}' or replace it")
            return token, None
        if kind == "lineage":
            m = re.search(r"Columns\[([^\]]+)\]\}$", text)
            return self.column(m.group(1) if m else text), None
        if kind == "brk":
            return self.column(text[1:-1]), None
        if kind == "op" and text == "(":
            inner, k = self.ternary()
            self.take(")")
            return f"({inner})", k
        if kind == "id":
            if self.peek("("):
                return self.function(text)
            if text.upper() in ("TRUE", "FALSE"):
                return text.lower(), "bool"
            if text.upper() == "NULL":
                return "null", None
            return self.column(text), None
        raise ValueError(f"unexpected '{text}'")

    @staticmethod
    def column(name):
        return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else '"' + name.replace('"', '""') + '"'

    def function(self, name):
        upper = name.upper()
        self.take("(")
        if upper == "NULL":  # NULL(DT_I4): a typed null
            typ = self.take()[1].upper()
            while not self.peek(")"):
                self.take()
            self.take(")")
            if typ not in _CAST_TYPES:
                self.flag(f"cast to {typ} has no verified translation")
            return f"cast(null as {_CAST_TYPES.get(typ, ('varchar', None))[0]})", _CAST_TYPES.get(typ, ("", None))[1]
        args = []
        while not self.peek(")"):
            args.append(self.ternary())
            if self.peek(","):
                self.take(",")
        self.take(")")
        a = [sql for sql, _k in args]

        def part(i):
            p = _DATEPARTS.get(a[i].strip("'").lower()) if i < len(a) else None
            if p is None:
                self.flag(f"date part {a[i] if i < len(a) else '?'} in {upper} has no verified translation")
            return p

        if upper == "ISNULL" and len(a) == 1:
            return f"({a[0]} is null)", "bool"
        if upper == "REPLACENULL" and len(a) == 2:
            return f"coalesce({a[0]}, {a[1]})", args[0][1] or args[1][1]
        if upper == "LEN" and len(a) == 1:
            return f"length({a[0]})", "num"
        if upper in ("LEFT", "RIGHT") and len(a) == 2:
            return f"{upper.lower()}({a[0]}, {a[1]})", "str"
        if upper == "SUBSTRING" and len(a) == 3:
            return f"substring({a[0]}, {a[1]}, {a[2]})", "str"
        if upper == "REPLICATE" and len(a) == 2:
            return f"repeat({a[0]}, {a[1]})", "str"
        if upper == "FINDSTRING" and len(a) == 3:
            if a[2] != "1":
                self.flag("FINDSTRING with an occurrence other than 1 has no verified translation")
            return f"strpos({a[0]}, {a[1]})", "num"
        if upper == "GETDATE" and not a:
            return "current_timestamp", "date"
        if upper == "GETUTCDATE" and not a:
            self.flag("GETUTCDATE: current_timestamp is used; check the time zone of the target session")
            return "current_timestamp", "date"
        if upper == "DATEADD" and len(a) == 3:
            p = part(0) or "day"
            if re.fullmatch(r"-?\d+", a[1]):
                return f"({a[2]} + interval '{a[1]} {p}')", "date"
            return f"({a[2]} + ({a[1]}) * interval '1 {p}')", "date"
        if upper == "DATEPART" and len(a) == 2:
            return f"extract({part(0) or 'day'} from {a[1]})", "num"
        if upper in _SAME_NAME:
            return f"{name}({', '.join(a)})", _SAME_NAME[upper]
        self.flag(f"function {upper} has no verified translation")
        return f"{name}({', '.join(a)})", None

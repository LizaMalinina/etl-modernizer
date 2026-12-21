"""SSIS expressions to SQL.

A small recursive-descent parser for the SSIS expression language (derived
columns, conditional splits) that writes SQL for the target dialect. Anything
it does not know is flagged, never guessed: translate_expr_ex returns the
reasons along with the text.
"""
from __future__ import annotations

import re
import typing

import sqlglot
from sqlglot import exp

from .sqlx import SQL_ERRORS, is_plain_identifier, snake


def translate_expr(expr: str | None, dialect: str) -> tuple[str, bool]:
    """SSIS expression -> SQL in the target dialect. Returns (sql, confident)."""
    sql, ok, _reasons = translate_expr_ex(expr, dialect)
    return sql, ok


def translate_expr_ex(expr: str | None, dialect: str) -> tuple[str, bool, list[str]]:
    """As translate_expr, plus the reasons why the result is not confident."""
    sql, reasons, variables = _ExprParser(expr).translate()
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
        if dialect in ("tsql", "fabric"):
            tree, extra = _for_tsql(tree)
            reasons = reasons + [r for r in extra if r not in reasons]
        for column in tree.find_all(exp.Column):  # quote a column name where this target needs it, and only there
            column.this.set("quoted", not is_plain_identifier(column.name, dialect))
        sql = tree.sql(dialect=dialect)
    except SQL_ERRORS:
        reasons = reasons + [f"could not be rewritten for {dialect}"]
    for token, name in variables.items():
        sql = re.sub(token, lambda _m, n=name: "{{ var('%s', 'null') }}" % n, sql, flags=re.I)  # type: ignore[misc]  # mypy cannot infer a lambda that binds a default argument
    return sql, not reasons, reasons


def _interval_parts(node: exp.Expr) -> tuple[str, str] | None:
    """(amount as text, unit) of an INTERVAL literal, or None."""
    if not isinstance(node, exp.Interval):
        return None
    text = node.this.name if node.this is not None else ""
    unit = typing.cast(exp.Expr, node.unit).name if node.args.get("unit") is not None else ""  # unit is args["unit"]: tested in this line
    m = re.fullmatch(r"(-?\d+)\s*([A-Za-z]*)", text.strip())
    if not m or not (unit or m.group(2)):
        return None
    return m.group(1), (unit or m.group(2)).upper()


def _for_tsql(tree: exp.Expr) -> tuple[exp.Expr, list[str]]:
    """Rewrite what T-SQL cannot say as written. Returns (tree, reasons it is still not safe)."""
    reasons = []

    def fix(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Add):
            parts = _interval_parts(node.expression)
            if parts:  # d + interval '5 day' -> DATEADD(DAY, 5, d)
                return exp.DateAdd(this=node.this, expression=exp.Literal.number(parts[0]), unit=exp.var(parts[1]))
            mul = node.expression
            if isinstance(mul, exp.Mul) and _interval_parts(mul.expression):  # d + (n) * interval '1 day'
                return exp.DateAdd(this=node.this, expression=mul.this, unit=exp.var(typing.cast("tuple[str, str]", _interval_parts(mul.expression))[1]))  # not None: tested in the line above
        if isinstance(node, (exp.Cast, exp.TryCast)) and node.to.is_type(*exp.DataType.TEXT_TYPES) and not node.to.expressions:
            node.set("to", exp.DataType.build("VARCHAR(MAX)", dialect="tsql"))
        return node

    tree = tree.transform(fix)
    if tree.find(exp.Boolean) is not None:
        reasons.append("TRUE / FALSE as a value: T-SQL has no boolean values, use 1 / 0 or a bit")
    if tree.find(exp.Interval) is not None:
        reasons.append("interval arithmetic that could not be turned into DATEADD")
    return tree, reasons


def ssis_expr(expr: str | None) -> tuple[str, bool]:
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
_BINARY: list[dict[str, str | None]] = [  # lowest to highest precedence: (operators, SQL operator or None when it has no safe mapping)
    ({"||": "or"}), ({"&&": "and"}), ({"|": None}), ({"^": None}), ({"&": None}),
    ({"==": "=", "!=": "<>"}), ({"<": "<", ">": ">", "<=": "<=", ">=": ">="}), ({"<<": None, ">>": None}),
    ({"+": "+", "-": "-"}), ({"*": "*", "/": "/", "%": "%"}),
]


_Token = tuple[str, str]  # (kind: a group name of _TOKEN, text)
_Typed = tuple[str, str | None]  # (SQL text, kind of value: "num", "str", "bool" or "date"; None when it is not known)


class _ExprParser:
    # None when the text could not be split into tokens. translate() returns before any other method reads them.
    toks: list[_Token] | None
    reasons: list[str]
    variables: dict[str, str]  # placeholder in the SQL text -> name of the dbt var

    def __init__(self, text: str | None) -> None:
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
                self.toks.append((typing.cast(str, m.lastgroup), m.group()))  # every alternative of _TOKEN is a named group

    def flag(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)

    def translate(self) -> tuple[str, list[str], dict[str, str]]:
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
    def peek(self, value: str | None = None) -> _Token | None:
        if self.i >= len(typing.cast("list[_Token]", self.toks)):
            return None
        kind, text = typing.cast("list[_Token]", self.toks)[self.i]
        return (kind, text) if value is None or (kind == "op" and text == value) else None

    def take(self, value: str | None = None) -> _Token:
        tok = self.peek(value)
        if tok is None:
            raise ValueError(f"expected '{value}'" if value else "unexpected end")
        self.i += 1
        return tok

    # ---- grammar
    def ternary(self) -> _Typed:
        cond, kind = self.binary(0)
        if self.peek("?"):
            self.take("?")
            a, ka = self.ternary()
            self.take(":")
            b, kb = self.ternary()
            return f"case when {cond} then {a} else {b} end", ka or kb
        return cond, kind

    def binary(self, level: int) -> _Typed:
        if level == len(_BINARY):
            return self.unary()
        ops = _BINARY[level]
        left, kind = self.binary(level + 1)
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ops:  # type: ignore[index]  # peek() is a token: tested first in this line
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

    def unary(self) -> _Typed:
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
        if kind == "op" and text == "(" and self.i + 1 < len(typing.cast("list[_Token]", self.toks)) and typing.cast("list[_Token]", self.toks)[self.i + 1][1].upper().startswith("DT_"):
            return self.cast()
        return self.primary()

    def cast(self) -> _Typed:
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

    def primary(self) -> _Typed:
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
    def column(name: str) -> str:
        """A column in the generic SQL the parser writes: quoted unless the name is plain for every target.

        A column called User or Order must not be read as a keyword. translate_expr_ex decides the quoting again for its target.
        """
        return name if is_plain_identifier(name) else '"' + name.replace('"', '""') + '"'

    def function(self, name: str) -> _Typed:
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

        def part(i: int) -> str | None:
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

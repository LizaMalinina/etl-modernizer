"""Text that comes from a package and is written into a generated file.

A package is input from outside. Its names, expressions and SQL end up in
files that other programs interpret: dbt renders Jinja everywhere in a model
file, comments and string literals included; a line break ends a `--` comment;
a spreadsheet runs a CSV cell that starts with `=`. Every generated file goes
through one of the functions below, so that text from a package stays text.
"""
from __future__ import annotations

import re
from typing import TypeVar

_T = TypeVar("_T")

_OPENERS = re.compile(r"\{\{|\{%|\{#")
# The only Jinja the generator writes into the body of a model, a test or an analysis.
_GENERATED = re.compile(
    r"\{\{ ref\('[A-Za-z0-9_]+'\) \}\}|\{\{ this \}\}|\{\{ var\('[A-Za-z0-9_]+', 'null'\) \}\}"
    r"|\{% if is_incremental\(\) %\}|\{% else %\}|\{% endif %\}")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_NUMBER = re.compile(r"[+-]?\d+(?:[.,]\d+)?")


def one_line(text: object) -> str:
    """The text on one line: every run of white space, line breaks included, becomes one space."""
    return " ".join(str(text).split())


def literal(text: object) -> str:
    """The text with every opening Jinja delimiter written so that dbt prints it instead of running it."""
    return _OPENERS.sub(lambda found: "{{ '%s' }}" % found.group(), str(text))


def body(text: str) -> str:
    """SQL the generator assembled: its own Jinja is kept, any other opening delimiter is printed as text.

    A piece of package text that is spelled exactly like one of the generator's
    own constructs is kept too. Those constructs only name a model, this model
    or a variable; none of them runs anything.
    """
    out, position = [], 0
    for found in _GENERATED.finditer(text):
        out += [literal(text[position:found.start()]), found.group()]
        position = found.end()
    return "".join(out) + literal(text[position:])


def comment(text: object) -> str:
    """Text for a SQL comment: one line, cannot close a block comment, no Jinja."""
    return literal(one_line(text).replace("*/", "* /"))


def in_comment(text: object) -> str:
    """As comment(), for text placed inside SQL that body() will go over afterwards."""
    return one_line(text).replace("*/", "* /")


def jinja_string(text: object) -> str:
    """The text as a quoted string inside a Jinja expression, for source() and ref() arguments."""
    return "'" + str(text).replace("\\", "\\\\").replace("'", "\\'") + "'"


def csv_cell(value: _T) -> _T | str:
    """A CSV cell that a spreadsheet will not take for a formula: a leading apostrophe is added where one could be. A plain number is left as it is."""
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_START) and not _NUMBER.fullmatch(text) else value

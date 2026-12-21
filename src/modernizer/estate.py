"""Keep one package's failure that package's.

The tool reads files it did not write. Assessment, generation and lineage
work on the whole estate at once, so an input that one of them cannot handle
would stop the run for every package. Each package is therefore run through
all three on its own first; one that raises is replaced by the same stand-in
the parser uses for a file it cannot read, which is scored as manual work.
"""
from __future__ import annotations

from . import collineage
from .assess import assess
from .dbtgen import Generator
from .dtsx import Package, unreadable_package


def isolate(packages: list[Package], target: str = "fabric") -> tuple[list[Package], list[tuple[str, str]]]:
    """The packages, with every one the tool fails on replaced by an unreadable_package stand-in.

    Returns (packages, [(package name, reason)]). A package that only fails together with
    others is not caught here.
    """
    kept, failed = [], []
    for package in packages:
        try:
            result = assess([package])
            Generator([package], result, target).run().render()
            collineage.column_lineage([package])
        except Exception as error:  # noqa: BLE001 - any failure is this package's, whatever its kind; RecursionError included
            reason = f"the tool failed on this package ({type(error).__name__}: {' '.join(str(error).split())[:160]}); assess it by hand"
            stand_in = unreadable_package(package.path, reason)
            stand_in.name = package.name
            kept.append(stand_in)
            failed.append((package.name, reason))
        else:
            kept.append(package)
    return kept, failed

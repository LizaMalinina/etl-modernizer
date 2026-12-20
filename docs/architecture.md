# Architecture

Read as ports and adapters, the tool has one input side, one core and several
output sides.

| Part | Role | Modules |
|---|---|---|
| Input adapter | Reads SSIS `.dtsx` and `.conmgr` files into plain dataclasses (`Package`, `Task`, `DataFlow`, `Component`) | `dtsx.py` |
| Input adapter | Reads stored procedure source into inventories | `procs.py` |
| Core | Scores every item, derives lineage, dependencies and migration waves | `assess.py` |
| Core | Turns a data flow into ordered relational steps; translates T-SQL and SSIS expressions | `dbtgen.py` (`build_flow`), `sqlx.py` |
| Output adapter | Writes the dbt project | `dbtgen.py` (`write`) |
| Output adapter | Writes reconciliation queries and the runbook | `reconcile.py` |
| Output adapter | Creates stand-in source tables | `standin.py` |
| Core | Follows lineage ids from destination columns to source columns | `collineage.py` |
| Output adapter | Writes the HTML report and the crypto inventory | `report.py`, `crypto.py` |
| Driver | Command line | `cli.py` |

A second input format (Azure Data Factory, Informatica) should only need a new
input adapter. Today it would need more, because the boundary is not clean.

## Where the boundary leaks

These were counted by an independent review, not estimated.

- **SSIS property names are read outside the parser 35 times** (17 in
  `dbtgen.py`, 12 in `assess.py`, 6 in `standin.py`): `SqlCommand`,
  `OpenRowset`, `JoinToReferenceColumn`, `CopyFromReferenceColumn`,
  `AggregationType`, `JoinType`, `ColumnType` and the lineage-id pattern. The
  parser already normalises some facts (`lookup_no_match`, access modes, column
  mappings, input types); lookups, aggregates and conversions should follow.
- **Records are untyped.** Assessment items and generated models are
  dictionaries that several modules read and change.
- **Rendering and writing are one step.** `Generator.write` builds the text of
  every file and writes it, so the text cannot be tested without a disk.
- **Long functions.** `build_flow` is about 230 lines, `assess` about 160.

## Refactors, smallest first

Tracked as issues.

1. Done: `sqlx.TableId` is the one place a table id is split, and
   `sqlx.table_id` the one place it is built from a name in SQL, so a catalog
   written in a query is kept and a catalog may contain dots. Ids are still
   passed around as strings (they are dictionary keys and report text).
2. Typed facts from the parser (`LookupSpec`, `AggregateSpec`, what a component
   reads and writes), so that nothing outside `dtsx.py` reads a property name.
3. A `Model` dataclass and a `render_model()` that returns text.
4. The SSIS expression parser in its own module.
5. Later: one handler per component kind instead of one long function.

## What already follows the pattern

- Type names and identifiers are rendered for the target in two helpers
  (`sqlx.render_type`, `sqlx.is_plain_identifier`), not at each call site.
- Dialect rewrites for T-SQL sit in one function (`sqlx._for_tsql`).
- Reconciliation and stand-in tables work from the generator's result and do
  not parse packages themselves, apart from the property reads listed above.

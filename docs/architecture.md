# Architecture

Read as ports and adapters, the tool has one input side, one core and several
output sides.

| Part | Role | Modules |
|---|---|---|
| Input adapter | Reads SSIS `.dtsx` and `.conmgr` files into plain dataclasses (`Package`, `Task`, `DataFlow`, `Component`) | `dtsx.py` |
| Input adapter | Reads stored procedure source into inventories | `procs.py` |
| Core | Scores every item, derives lineage, dependencies and migration waves | `assess.py` |
| Core | Turns a data flow into ordered relational steps; translates T-SQL and SSIS expressions | `dbtgen.py` (`build_flow`), `sqlx.py`, `ssisexpr.py` |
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

- **SSIS property names are still read outside the parser**: `SqlCommand`,
  `OpenRowset`, `JoinToReferenceColumn`, `CopyFromReferenceColumn`,
  `JoinType`, `ColumnType` and the lineage-id pattern. The parser normalises
  `lookup_no_match`, access modes, column mappings, input types, the full type
  of output columns (`ColumnType`) and what an aggregate computes
  (`Aggregation`); lookups, merge joins and slowly changing dimensions should
  follow.
- **Records are untyped.** Assessment items and generated models are
  dictionaries that several modules read and change.
- **Long functions.** `build_flow` is about 230 lines, `assess` about 160.

## Refactors, smallest first

Tracked as issues.

1. Done: `sqlx.TableId` is the one place a table id is split, and
   `sqlx.table_id` the one place it is built from a name in SQL, so a catalog
   written in a query is kept and a catalog may contain dots. Ids are still
   passed around as strings (they are dictionary keys and report text).
2. Partly done: the parser states the full type of every output column
   (`dtsx.ColumnType`) and what an aggregate computes (`dtsx.Aggregation`).
   Still to do: lookups (`LookupSpec`), merge joins and slowly changing
   dimensions, so that nothing outside `dtsx.py` reads a property name.
3. Half done: `Generator.render()` returns every file as text and `write()`
   only writes it. Models are still dictionaries; a `Model` dataclass is open.
4. Done: the SSIS expression parser is its own module, `ssisexpr.py`.
5. Later: one handler per component kind instead of one long function.

## What already follows the pattern

- Type names and identifiers are rendered for the target in two helpers
  (`sqlx.render_type`, `sqlx.is_plain_identifier`), not at each call site.
- Dialect rewrites for T-SQL sit in one function (`sqlx._for_tsql`).
- Reconciliation and stand-in tables work from the generator's result and do
  not parse packages themselves, apart from the property reads listed above.

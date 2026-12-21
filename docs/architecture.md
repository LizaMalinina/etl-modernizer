# Architecture

Read as ports and adapters, the tool has one input side, one core and several
output sides.

| Part | Role | Modules |
|---|---|---|
| Input adapter | Reads SSIS `.dtsx` and `.conmgr` files into plain dataclasses (`Package`, `Task`, `DataFlow`, `Component`) | `dtsx.py` |
| Input adapter | Reads stored procedure source into inventories | `procs.py` |
| Core | Scores every item, derives lineage, dependencies and migration waves | `assess.py` |
| Core | Runs each package on its own first, so that one failure stays that package's | `estate.py` |
| Core | Keeps text from a package from being read as Jinja, SQL or a formula in a generated file | `safetext.py` |
| Core | Turns a data flow into ordered relational steps, one handler per kind of component; translates T-SQL and SSIS expressions | `dbtgen.py` (`Flow`), `sqlx.py`, `ssisexpr.py` |
| Output adapter | Renders the dbt project as text and writes it | `dbtgen.py` (`render`, `write`) |
| Output adapter | Writes reconciliation queries and the runbook | `reconcile.py` |
| Output adapter | Creates stand-in source tables | `standin.py` |
| Core | Follows lineage ids from destination columns to source columns | `collineage.py` |
| Output adapter | Writes the HTML report with its lineage picture, the Mermaid file and the crypto inventory | `report.py`, `crypto.py` |
| Driver | Command line | `cli.py` |

A second input format (Azure Data Factory, Informatica) needs a new input
adapter that fills the same dataclasses. The limits of that claim are below.

## The boundary

- **Only the parser knows the package format.** `dtsx.py` states what each
  component does as typed facts: `query`, `table_name`, `Lookup`, `MergeJoin`,
  `Derivation`, `Conversion`, `Aggregation`, `DimensionRoles`, `ColumnType` and
  `ColumnFacts` for a single column. No other module reads a raw property or
  names one. `tests/test_parser_facts.py` fails when one does.
- **A generated model is a `Model` dataclass**, and `Generator.render()` returns
  every file as text before `write()` touches the disk.
- **An assessment item is a dictionary on purpose.** It is the row written to
  `assessment.json`; its keys are declared in `assess.Item`. The other rows
  that are written out have a `TypedDict` too: lineage rows, inventory rows,
  the reconciliation summary, the result of `assess()`.
- **Every function states its types** and `mypy` checks them in CI, with
  containers saying what they hold. Recurring shapes have a name (`Props`,
  `Edge`, `Cte`, `Statement`).

## Where the boundary still leaks

- The facts are computed from the raw property dictionary, which stays on
  `Component`. A second input adapter would build the same facts another way;
  until one exists the split between "raw" and "fact" is tested only by the
  rule above.
- Component kinds (`lookup`, `merge_join`, `scd`) are SSIS's vocabulary. Another
  tool's transformations have to be mapped onto them or added as new kinds
  with their own handler in `Flow`.
- The generator imports two output adapters: `dbtgen.py` uses the type
  inference in `reconcile.py` and the column inventory in `standin.py`. Both
  belong in a core module of their own. There are also three tables of SSIS
  type codes (`dbtgen.DTYPES`, `standin.DUCKDB_TYPES`, the classes in
  `reconcile.py`); a test checks that they know the same codes.
- The parser-boundary test is a list of forbidden names, not a proof: a
  property name it does not list would pass.
- Table ids are passed around as strings (they are dictionary keys and report
  text); `sqlx.TableId` is the one place they are split and built.
- `assess` is about 160 lines in one function.

## Refactors done

1. `sqlx.TableId` is the one place a table id is split, and `sqlx.table_id`
   the one place it is built from a name in SQL.
2. The parser states column types, aggregations, lookups, merge joins,
   derivations, conversions and dimension roles as typed facts.
3. `Generator.render()` is apart from `write()`, and a model is a dataclass.
4. The SSIS expression parser is its own module, `ssisexpr.py`.
5. `Flow` builds a data flow's SQL with one method per kind of component.

## What already follows the pattern

- Type names and identifiers are rendered for the target in two helpers:
  `sqlx.render_type`, and `sqlx.is_plain_identifier` with the reserved words
  of each target.
- What only T-SQL needs sits in three places: `ssisexpr._for_tsql` rewrites
  expressions, `sqlx.render_type` gives a bare text type a length, and
  `sqlx.to_dbt_sql` decides how `+` between columns is treated.
- Text from a package reaches a generated file only through `safetext.py`.
- Reconciliation and stand-in tables work from the generator's result and the
  parser's facts; they do not read packages themselves.

# etl-modernizer

A command line tool that reads a folder of SSIS packages (`.dtsx`) and produces
a migration assessment, a draft dbt project, reconciliation queries for
cutover, and an inventory of the cryptographic dependencies of the
connections.

```
pip install -e .
modernizer assess path/to/ssis --out out --target fabric
```

Python 3.11 to 3.13; CI runs the tests on all three on Linux and on 3.13 on
Windows. `pip install -e ".[demo]"` adds dbt and DuckDB to build the draft
project, `".[dev]"` adds the tests and the linter, and `-c constraints.txt`
installs the exact versions the tests last ran with.

Packages are treated as input from outside. Names and expressions from a
package are written into the generated files as text: dbt runs any Jinja it
finds in a model, comments included, so every file the tool writes is checked
to hold only the tool's own. A package the tool fails on is scored as manual
work and the others are still assessed.

## What you get

| Output | What it is |
| --- | --- |
| `out/report.html` | One-page assessment: size, effort range, migration order, manual hotspots, lineage, crypto findings |
| `out/dbt_project/` | Draft dbt project: sources, one staging model per source table, intermediate and mart models, tests, snapshots, `MIGRATION_NOTES.md` |
| `out/reconciliation/` | Per model, a query for the old table; `RUNBOOK.md`; `models.csv` |
| `out/dbt_project/analyses/reconciliation/` | Per model, the matching query for the new model |
| `out/column_lineage.csv` | Per target column: the source columns it is made from, the components that changed it, or why it could not be traced |
| `out/crypto_inventory.csv` | Every connection with its exposure and a priority |
| `out/assessment.json` | Everything above as data |
| `out/lineage.mmd` | Table lineage as a Mermaid diagram |

Targets: `fabric`, `tsql`, `snowflake`, `databricks`, `bigquery`, `postgres`, `duckdb`.

## What it converts

| SSIS | dbt |
| --- | --- |
| OLE DB / ADO.NET source (table or query) | `ref()` to a staging model or to the model that loads the table; T-SQL transpiled to the target dialect |
| Each table read from a source system | one thin staging model `stg_<source>__<table>`, the only place a `source()` is read |
| Each table the estate loads | `dim_*` / `fct_*` in `marts` when the table is named as a dimension or fact, otherwise `int_*` in `intermediate` |
| Lookup | join chosen from the package: inner join when unmatched rows are redirected, anti-join for the no-match output and for the error output, left join otherwise. A `relationships` test is added when the reference table is loaded by the estate and there is one join column; a lookup that must match and gets no test is marked for review with a note |
| Derived column, conditional split, data conversion | select expressions and where clauses; SSIS expressions translated, flagged with a reason when not certain |
| Aggregate, union all | group by, union all |
| Merge join | join on the first sort key columns of the two inputs, as the package states them, with the output columns and the left and right side from the package; `is not distinct from` when the package matches NULL keys |
| Slowly changing dimension | model plus dbt snapshot |
| OLE DB destination | final select with the destination table's column names, from the destination's column mapping |
| `INSERT ... SELECT`, `MERGE` in Execute SQL tasks | table or incremental model with a unique key |
| "Insert only new keys" (`NOT EXISTS` against the target) | incremental model, anti-join removed |
| Reject rows to a flat file | warn-level singular test |
| Export to a flat file or blob storage | model holding the exported rows; the export itself is listed for the scheduler |
| Union All | `union all` with the package's column mapping; unmapped columns are NULL |
| Conditional split | a row leaves through the first output whose condition it meets, in the order SSIS tests them; the rest goes to the default output |
| Sort that removes duplicate sort values | one row per sort key, marked for review: which row is kept is not defined, as in SSIS |
| Truncate, plain sort, multicast, row count | dropped, with the reason |
| Disabled task, or anything in a disabled container | listed as disabled; nothing is generated for it |
| Execute Package, precedence constraints | replaced by the dbt DAG; listed for the scheduler |

It also finds columns that other packages read from a table but that no data
flow produces (identity keys, current-row flags created by old DDL) and says so
instead of generating SQL that fails.

## What it does not convert

Each of these is counted, scored and listed as manual work rather than dropped. Known gaps in that promise are listed under limits.

- Script tasks, script components, OLE DB commands, custom tasks and custom
  pipeline components.
- Stored procedures, whether called from an Execute SQL task or used as a data
  flow source. Their bodies are not in the package. A source that calls a
  procedure becomes a typed, empty placeholder so the rest of the model still
  compiles. With `--procedures <folder of .sql>` each call is sized from the
  procedure's body (statements, cursors, loops, dynamic SQL) instead of a flat
  score; procedures are still not translated.
- Loads that read and write the same table (a cycle in dbt terms), tables
  loaded by several tasks, and merge joins whose package does not state the
  sort keys of both inputs (the join condition is then left as a TODO).
- Fuzzy Lookup, Term Extraction, Term Lookup, Data Mining Query, lookups
  against a cache connection.
- Rows that leave a component through its error output, other than a lookup's:
  which rows fail at run time is not in the package, so the step is an empty
  placeholder.
- A conversion to a type with no one meaning on every target (a time of day, a
  timestamp with offset), an aggregate whose input column the package does not
  state, a destination that names no table.
- In Execute SQL tasks: a MERGE that deletes, updates conditionally or sets
  other values than it inserts; a statement that reads a temporary table or a
  table function. A statement that writes to a temporary table or a table
  variable makes no model: that table only exists while the task runs.
- Tables or queries supplied by a variable or a property expression at run time.
- Package files it cannot read: package format below 6 (SSIS 2005/2008),
  encrypted packages, invalid XML.

No LLM is used anywhere.

## Reconciliation

For every model, `modernizer assess` writes a pair of queries that return the
same rows on both sides: a row count, and per column a non-null count plus a
sum (numbers), distinct count and total length (text) or first and last day
(dates). Aggregates are used instead of a hash because hash functions and the
text form of numbers and dates differ between SQL Server and the target.

Which checks a column gets depends on its type. A data flow states it in the
destination's column mapping. A model built from an Execute SQL task has no
such mapping, so its column types are taken, in this order, from the DDL of
the table it loads (`--ddl <.sql file or folder>` with the CREATE TABLE
scripts), from the types of that table in another package, and from what the
select itself settles (a cast, a literal, `sum`, `upper`, `min` of a typed
column). A column whose type none of these gives is compared on non-null count
only; nothing is guessed.

```
modernizer reconcile-diff old/fct_sales.csv new/fct_sales.csv --tolerance 0.01
```

prints every check that differs and exits with status 1 if there is one. It
exits with status 2 when it could not compare: a file is missing, or has no
`row_count` check (an empty or unreadable result). The
tolerance applies to sums only. The
cutover procedure is in [`src/modernizer/reconciliation-runbook.md`](src/modernizer/reconciliation-runbook.md),
which is also written to `out/reconciliation/RUNBOOK.md`.

## Column-level lineage

SSIS identifies every pipeline column by the id of the output column that
produced it, and every input column carries that id. The tool follows those
ids from each destination column back through derived columns, conversions,
lookups, unions, merge joins and sorts to the source component, and from there
to the table column. Nothing is inferred from column names.

```
modernizer column-impact path/to/ssis AdventureWorksLTDW2012.SalesLT.Address.City
1 target column(s) depend on AdventureWorksLTDW2012.SalesLT.Address.City:
  AdventureWorksLTDW2012.Staging.StgAddress.City
```

The tool keeps three levels of knowledge apart and never mixes them:

- **certain** (`sources`): the package states that the value is made from these columns;
- **possible** (`possible_sources`): the package narrows the answer to a set but
  does not say which, so the row is marked for manual verification;
- **unknown**: nothing can be said, and the note gives the reason.

Each row of `column_lineage.csv` has a kind:

| Kind | Meaning |
|---|---|
| copied, renamed | one source column, unchanged |
| derived | computed, converted, looked up, or made from several columns |
| constant | a literal; the `value` column shows it, for example `"N/A"` or `CAST(1 AS BIT)` |
| generated | made from no column but not a literal: an SSIS variable, a function such as `GETDATE()`, a row count; `value` shows the expression |
| procedure | ends at the result of a stored procedure or table function, which the package does not open |
| uncertain | at least part of the answer is a list of candidates in `possible_sources`; verify manually |
| partial, unresolved | some or all of the chain could not be followed; the note says why |

Where candidates come from:

- A column computed, or possibly overwritten, by a script, custom or text
  mining component: its code is not readable from the package, but the columns
  it reads are. Example from a real package: `RowHash`, computed by a custom
  "Row Hash" component, lists the columns that component reads.
- A query column that is not qualified with a table, in a query that joins
  several tables: it comes from one of them, and all are listed.
- An unqualified column in a MERGE: it belongs to the target or to the source.
- A table or query that comes from an SSIS variable at run time: only the
  design-time value is in the package.
- A lookup on a cache connection that is filled in more than one place.
- A derived column expression that names a column without its column id.

A candidate is never reported as a source, and `modernizer column-impact`
prints certain and possible dependencies separately, follows tables that are
loaded by one flow and read by another, and says how many columns are untraced.
The output is deterministic: the same packages always give the same file, byte
for byte, with the same version of the SQL library (`constraints.txt`). The one
exception is the date on `report.html`; set `SOURCE_DATE_EPOCH` to fix it.

In the CSV files a cell that a spreadsheet could take for a formula (it starts
with `=`, `+`, `-` or `@` and is not a number) gets a leading apostrophe;
`assessment.json` holds the values as they are. An `INSERT` without a column
list fills its table by position, so its rows are named `(column 1)`,
`(column 2)`: the table's column names are not in the package.

On the 105 distinct real packages there are 1,047 rows:

| Outcome | Columns | Share |
|---|---|---|
| Traced to source columns, or a constant or generated value | 713 | 68.1 % |
| Ends at a stored procedure result | 302 | 28.8 % |
| Candidates listed, needs verification | 12 | 1.1 % |
| Unresolved | 20 | 1.9 % |

The 20 unresolved rows are: columns that come from a script component which
produces rows without reading any column (9), a script component that ends a
data flow, whose target the tool does not read (3), and two incomplete packages
whose data flows refer to columns that do not exist (8).

Traced besides destinations: INSERT ... SELECT, SELECT ... INTO, MERGE and
UPDATE statements in Execute SQL tasks, INSERT ... EXEC (it ends at the
procedure's result, by position), and OLE DB commands that run an UPDATE or
INSERT per row (each `?` is the input column mapped to that parameter).

Reported as one unresolved row rather than left out: script components and
procedure-calling OLE DB commands that end a data flow. What is still not
traced is listed in issue 17.

The synthetic sample packages record no column mappings, so their data flows
are reported as unresolved; their INSERT ... SELECT and MERGE statements are
traced.

## Status and evidence

The tool was first built on five synthetic packages in `samples/ssis`. It has
since been run on 137 real package files from four public repositories, all
under the MIT licence:

| Repository | Packages | What it is |
|---|---|---|
| microsoft/sql-server-samples | 1 | WideWorldImporters daily ETL (94 tasks) |
| PacktPublishing/SQL-Server-2017-Integration-Services-Cookbook | 109 | book samples |
| PacktPublishing/ETL-with-Azure-Cookbook | 20 | book samples |
| PacktPublishing/Azure-Data-Engineering-Cookbook | 7 | book samples |

105 of the 137 files are distinct; the rest are build copies or repeats across
chapters. Results before and after the hardening work, from
`tools/corpus_report.py`:

| Measure | Before | After |
|---|---|---|
| Packages that run through parse, assess and generate without an exception | 137 of 137 | 137 of 137 |
| Packages where every executable and component in the XML is accounted for | 131 of 137 | 137 of 137 |
| Packages with at least one unrecognised task or component type | 39 | 0 |
| Draft models marked AUTO although their SQL could not be parsed | 26 of 125 | 0 of 134 |
| Repositories that run as one estate (all packages together) | 3 of 4 | 4 of 4 |
| Data flow expressions translated with confidence | not comparable (see below) | 48 of 95 |

### Does the generated SQL run?

`tools/build_real_projects.py` generates a DuckDB project for each of the 105
distinct packages, creates every source table empty with the columns and types
the package mentions (`modernizer.standin`), and runs `dbt build`. This checks
that the SQL parses, that every referenced column exists and that types agree
where the package states them. It says nothing about results, because the
tables are empty.

| Generator status | Models | Built, first run | Built, after fixes |
|---|---|---|---|
| AUTO | 6 | 6 of 10 | 6 of 6 |
| REVIEW | 22 | 15 of 25 | 20 of 22 |
| MANUAL WORK NEEDED | 83 | 62 of 69 | 74 of 83 |
| All | 111 | 83 of 104 | 100 of 111 |

Model counts differ between the runs because exports became models and
several models were reclassified. The two REVIEW models that do not build are
skipped by dbt because a MANUAL model they depend on fails; neither has an
error of its own. The MANUAL failures are a merge join with an input that
nothing is connected to, a flow without a source and a lookup on a column that
the generator cannot trace. Six more models build since merge joins are
generated from the sort keys the package states; the same change put the left
and right input of those joins the right way round.

What the real packages exposed:

- Tasks inside event handlers and data flows of package format 6 were not
  read at all.
- Two packages with the same name in different folders crashed generation.
- A data flow source that calls a stored procedure produced a model marked
  AUTO with unparsed SQL in it.
- Lookups were always a left join, whatever the package said about unmatched
  rows.
- A derived column that replaces a column in place lost its expression.
- Running the generated SQL found more: T-SQL `+` used for string
  concatenation, Union All inputs with different columns, `Table.Column`
  references that broke when the table became a `ref()`, SSIS variables without
  a default, loads that read and write the same table, and models marked AUTO
  or REVIEW that could not be valid (missing input, merge join without keys).
- Project-level connection managers (`.conmgr`) were not read, so tables landed
  in a catalog called `unknown`.
- The old expression translator reported unknown functions as translated. The
  new one is confident only when every function, cast and operator has a
  checked mapping; its "before" figure is therefore not comparable. All 47
  flagged expressions are flagged for one reason: they read an SSIS variable.

15 of these packages are kept as test fixtures in `tests/fixtures/real`, with
licences and attribution. `tools/fetch_real_packages.py` downloads the full set
at pinned commits.

## Limits that remain

- **No client estate yet.** The real packages are vendor and book samples.
  They are simpler and cleaner than production packages, and three of the four
  repositories teach SSIS features one at a time. Expect new component types
  and expression functions on a real estate.
- **Effort figures are assumptions.** `effort.yml` holds starting values that
  have not been calibrated against a finished migration. The weights added for
  the new component and task types are estimates too.
- **Procedure-driven estates score as mostly manual.** On the WideWorldImporters
  ETL, 91 % of the points are manual, because its logic is in 53 stored
  procedure calls that the package only invokes. With the published procedure
  source (`--procedures`) all 53 calls are sized from their bodies and the
  share is 85 % manual; the sizing is a statement inventory by pattern
  matching, not a parse.
- **Expression coverage is narrow.** The corpus has 95 data flow expressions
  but only 15 distinct ones. Functions outside the tested list are flagged, not
  guessed. Translations are executed on DuckDB only; for Fabric they are
  checked to be T-SQL (DATEADD, bit, varchar lengths) but not run.
- **Not everything is caught yet.** Project connection files that cannot be
  read are ignored without a message. A schema or table name that contains a
  dot is not supported (a database name may).
- **Reserved words are quoted from each vendor's published list.** Only
  DuckDB's is checked against the engine; the others were read from the
  documentation in December 2026 and not run.
- **A package that only fails together with others still stops the run.**
  Each package is tried on its own first; a failure that needs two packages
  is not caught.
- **Real-package SQL runs on empty tables only.** The demo builds the synthetic
  estate with data. Models from the real packages are built on DuckDB against
  empty stand-in tables, so validity is checked and results are not. Nothing
  was run on Fabric or any other target.
- **Reconciliation queries were not run on SQL Server.** The old-side T-SQL is
  tested by transpiling it to DuckDB. Columns of models built from Execute SQL
  tasks are compared on non-null count only where their type is not known;
  pass the table DDL with `--ddl` to type them.
- **Package format 6 and 8 only** (SSIS 2012 and later). Older files are
  reported as unreadable and scored as manual work.
- **Control flow is not reproduced.** Loops, conditional precedence
  constraints, event handlers and Expression tasks are listed for the
  scheduler.
- **Reject files are recognised by name.** A file destination is a reject file
  when its name, its connection or the output feeding it says so (reject,
  error, invalid, no match and similar), or when a lookup's no-match output
  feeds it. Everything else is treated as an export.
- **Generated projects follow the layering rules, not all standards.** A
  generated project passes the naming and layering rules (N01 to N03, L01, L02)
  of the standards checker in the companion repository dbt-reference-warehouse.
  It keeps the old tables' column names on purpose, so that reconciliation
  lines up, and drafts have no contracts or column descriptions.
- It reads package files only. Row volumes, runtimes and data quality are
  invisible to it.
- The live TLS scan must run on a machine with OpenSSL 3.5+, otherwise it
  reports "inconclusive" rather than guess.

## Demo and tests

```
pip install -e ".[dev]" -c constraints.txt
pytest -q                  # 330 tests, including the real-package fixtures and a dbt build of their SQL
pytest -q -m "not slow"    # the same without the dbt build
ruff check src tests tools
mypy                       # every function of the package states its types
bash tools/run_demo.sh     # assess the sample estate, generate for DuckDB, build with dbt
```

The demo ends with `PASS=26 WARN=1` (19 models, of which 9 are staging models);
the warning is the reject-row test firing on purpose. `.github/workflows/tests.yml` runs the linter, the type checker, the tests and the demo on
Python 3.11, 3.12 and 3.13 for every pull request, and the tests on Windows.

```
python tools/fetch_real_packages.py                    # download the 137 real packages
python tools/corpus_report.py .cache/real_packages     # reproduce the first table above
python tools/build_real_projects.py .cache/real_packages   # build the generated SQL (about four minutes)
```

## Crypto inventory alone

```
modernizer crypto --ssis path/to/ssis --data-lifetime lifetimes.yml --endpoints endpoints.yml --keys path/to/certs --out inventory.csv
```

Priority combines the weakness with how long the data must stay confidential:
P0 is plaintext today, P1 is classical key exchange on data that must stay
secret for 10+ years, P3 is authentication only.

## Open work

Tracked as issues, not here: effort calibration (#6), more input formats (#8),
what the column lineage does not trace (#17), the remaining points of the
engineering audit (#29).

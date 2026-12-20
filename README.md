# etl-modernizer

Point it at a folder of SSIS packages. In seconds it tells you how big the migration to dbt is,
drafts the dbt project, and lists the cryptographic dependencies of the data platform.

```
pip install -e ".[demo]"
modernizer assess path/to/ssis --out out --target fabric
open out/report.html
```

## What you get

| Output | What it is |
| --- | --- |
| `out/report.html` | One-page assessment: size, effort range, migration order, manual hotspots, lineage, crypto findings |
| `out/dbt_project/` | Draft dbt project: sources, staging and mart models, tests, snapshots, `MIGRATION_NOTES.md` |
| `out/crypto_inventory.csv` | Every connection with its exposure and a priority |
| `out/assessment.json` | Everything above as data, for your own reporting |
| `out/lineage.mmd` | Table lineage as a Mermaid diagram |

Targets: `fabric`, `tsql`, `snowflake`, `databricks`, `bigquery`, `postgres`, `duckdb`.

## What it converts

| SSIS | dbt |
| --- | --- |
| OLE DB / ADO.NET source (table or query) | `source()` or `ref()`, T-SQL transpiled to the target dialect |
| Lookup | left join plus a `relationships` test |
| Derived column, conditional split, data conversion | select expressions and where clauses (SSIS expressions translated, flagged when unsure) |
| Aggregate, union all | group by, union all |
| Slowly changing dimension | model plus dbt snapshot |
| `INSERT ... SELECT`, `MERGE` in Execute SQL tasks | table or incremental model with a unique key |
| "Insert only new keys" (`NOT EXISTS` against the target) | incremental model, anti-join removed |
| Reject rows to a flat file | warn-level singular test |
| Truncate, sort, multicast, row count | dropped, with the reason |
| Execute Package, precedence constraints | replaced by the dbt DAG; listed for the scheduler |

It also finds columns that other packages read from a table but that no data flow produces
(identity keys, current-row flags created by old DDL) and says so instead of generating SQL that fails.

## What it does not do

- Script tasks, script components, stored procedures and OLE DB commands are counted and sized, not translated.
- It reads package files only. Row volumes, runtimes and data quality are invisible to it.
- Effort figures come from `effort.yml`. They are assumptions until calibrated on real projects.
- Every generated model is a draft with a status (auto, review, manual) and a TODO list.
- The live TLS scan must run on a machine with OpenSSL 3.5+, otherwise it reports "inconclusive" rather than guess.

## Honest status

Built and tested on five synthetic packages in `samples/ssis`, modelled on the SSIS 2012+ file format.
It has not yet been run on a real client estate; expect new component types and expression functions to appear there.
Unknown items are scored as manual work, never silently skipped.

## Demo

```
tools/run_demo.sh
```

Generates the sample estate, writes the Fabric-target deliverable to `out/`, then generates the same project
for DuckDB and builds it against tiny stand-in source databases to prove the SQL runs end to end.

## Crypto inventory alone

```
modernizer crypto --ssis path/to/ssis --data-lifetime lifetimes.yml --endpoints endpoints.yml --keys path/to/certs --out inventory.csv
```

Priority combines the weakness with how long the data must stay confidential:
P0 is plaintext today, P1 is classical key exchange on data that must stay secret for 10+ years, P3 is authentication only.

## Next steps worth building

1. Run on a real estate and calibrate `effort.yml`.
2. LLM-assisted translation of script code and stored procedures, with the same review flags.
3. Reconciliation queries: row counts and checksums old table versus new model.
4. More inputs: Azure Data Factory pipelines, Informatica, ODI.

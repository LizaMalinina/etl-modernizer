---
name: migration-reconciliation
description: Prove that a migrated table holds the same data as the table it replaces, across different database engines. Use when the user is cutting over from an old table to a new one (SQL Server to Fabric, Snowflake, Databricks, BigQuery, PostgreSQL or DuckDB), asks to reconcile, validate or compare old and new tables, or wants row count and checksum queries for a migration. Not for comparing two tables on the same engine row by row.
---

# Migration reconciliation

Compares an old SQL Server table with its replacement on another engine by
running one aggregate query on each side and diffing the two results. It works
for any pair of tables; no SSIS package or dbt project is needed.

Requires the `modernizer` command (`pip install` the etl-modernizer package).

## Why aggregates and not a hash

Hash functions and the text form of numbers and dates differ between engines,
so equal data gives different hashes. Each query instead returns one row per
check, `check_name, check_value`: the row count and, per column, the non-null
count plus a sum (numbers), distinct count and total length (text) or first and
last day (dates). These agree on any engine when the data agrees.

## Steps

1. **Get the column list with a class per column.** Ask the user for it, or
   derive it on the old server:

   ```sql
   select column_name + ':' + case
            when data_type in ('int','bigint','smallint','tinyint','decimal','numeric','money','smallmoney','float','real') then 'numeric'
            when data_type in ('char','varchar','nchar','nvarchar') then 'text'
            when data_type in ('date','datetime','datetime2','smalldatetime','datetimeoffset') then 'date'
            else 'other' end
   from information_schema.columns
   where table_schema = 'dw' and table_name = 'FactSales'
   order by ordinal_position;
   ```

   Leave out columns that are expected to differ: surrogate keys that the new
   platform generates, load timestamps, row versions. Say which ones were left
   out and why.

2. **Generate the pair.**

   ```
   modernizer reconcile-queries --old-table DWH.dw.FactSales --new-table analytics.fct_sales \
       --columns "OrderID:numeric, Customer Name:text, OrderDate:date, Notes" --target snowflake --out recon
   ```

   This writes `recon/old.sql` (T-SQL) and `recon/new.sql` (target dialect).

3. **Freeze the input.** Both sides must have processed the same source data.
   Do not compare while either load is running.

4. **Run both queries** and save each result as a two-column CSV.

5. **Compare.**

   ```
   modernizer reconcile-diff old.csv new.csv --tolerance 0.01
   ```

   Exit status 1 means at least one check differs. Numbers are compared as
   numbers; the tolerance is for sums of floating point columns.

## Reading a difference

| Difference | Usual cause |
|---|---|
| `row_count` | a filter or join changed, or the load windows differ |
| `<column>.non_null` only | a join that no longer matches, or a default the old table applied |
| `<column>.sum` | rounding or a data type change |
| `<column>.total_length` | trimming, or padding from `char` columns |
| `<column>.distinct` with equal row count | case or collation differences |
| `<column>.first_day` / `last_day` | time zone handling when a timestamp is cast to a date |

## Limits to state to the user

- Equal aggregates do not prove row-by-row equality. For tables that matter,
  follow up with a keyed comparison of a sample.
- Columns of class `other` are compared on non-null count only.
- The old-side query is written for SQL Server.

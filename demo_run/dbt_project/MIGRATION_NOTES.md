# Migration notes

Target dialect: `duckdb`. Every model is a draft: read the status and TODOs before trusting it.

## fct_gl_balance (MANUAL WORK NEEDED)

From `Load_Finance_GL` / `Load GL balances`, replaces `DWH.dw.FactGLBalance`.

- SSIS parameter(s) became dbt var(s) fct_gl_balance__param_1: set them or replace with an incremental filter
- 'Apply allocation rules' (script component, 37 lines) could not be converted: rows pass through unchanged until its logic is ported

## dim_customer (REVIEW)

From `Load_Dim_Customer` / `Load DimCustomer`, replaces `DWH.dw.DimCustomer`.

- slowly changing dimension: history columns ['Segment', 'CountryName', 'Region'] are tracked by snapshot dim_customer_snapshot; this model holds current values. Decide whether consumers read the model or the snapshot
- column CustomerKey is read by other models but never produced by the SSIS flow (identity column in the old table?): generated as a hash of CustomerID; old integer keys will not match
- column IsCurrent is read by other models: set to 1 because this model holds current rows only

## dim_product (REVIEW)

From `Load_Dim_Product` / `Insert new products`, replaces `DWH.dw.DimProduct`.

- 'insert only new keys' (NOT EXISTS against the target) became an incremental model keyed on ProductCode; note that dbt will also update existing keys unless merge_update_columns is restricted
- column ProductKey is read by other models but never produced by the SSIS flow (identity column in the old table?): generated as a hash of ProductCode; old integer keys will not match

## fct_sales (REVIEW)

From `Load_Fact_Sales` / `Load FactSales`, replaces `DWH.dw.FactSales`.

- no open points

## sales_daily (REVIEW)

From `Load_Fact_Sales` / `Refresh daily sales mart`, replaces `DWH.mart.SalesDaily`.

- MERGE became an incremental model keyed on OrderDateKey, ProductKey; the source query is not yet filtered to changed rows

## stg_price_list (REVIEW)

From `Load_Fact_Sales` / `Load price list`, replaces `DWH.stg.PriceList`.

- 'Price list file' reads a file: land it in a table with an ingestion step first (source ff_price_list)

## stg_customer (AUTO)

From `Load_Dim_Customer` / `Stage customers`, replaces `DWH.stg.Customer`.

- no open points

## stg_customer_segment (AUTO)

From `Load_Dim_Customer` / `Stage CRM segments`, replaces `DWH.stg.CustomerSegment`.

- no open points

## stg_product (AUTO)

From `Load_Dim_Product` / `Stage products`, replaces `DWH.stg.Product`.

- no open points

## stg_product_category (AUTO)

From `Load_Dim_Product` / `Stage product categories`, replaces `DWH.stg.ProductCategory`.

- no open points

## Work that does not become a dbt model

- `Load_Fact_Sales` / `For each price list file`: loop over files or values: move to ingestion or the scheduler
- `Load_Fact_Sales` / `Load price list`: file must be landed in a table by an ingestion step
- `Load_Finance_GL` / `Fetch FX rates from API`: custom C#/VB code: port to Python or an orchestrator task; 66 lines of code
- `Load_Finance_GL` / `Rebuild GL staging`: stored procedure: its body is not in the package and must be assessed separately
- `Load_Finance_GL` / `Flag closed periods`: in-place update: fold the rule into the model that builds the table
- `Load_Finance_GL` / `Mail on completion`: use scheduler alerting
- `Master_Nightly` / `Download partner files`: file transfer: move to an ingestion or scheduler task
- `Master_Nightly` / `Run Load_Dim_Customer`: replaced by the dbt DAG and the scheduler; runs Load_Dim_Customer.dtsx
- `Master_Nightly` / `Run Load_Dim_Product`: replaced by the dbt DAG and the scheduler; runs Load_Dim_Product.dtsx
- `Master_Nightly` / `Run Load_Fact_Sales`: replaced by the dbt DAG and the scheduler; runs Load_Fact_Sales.dtsx
- `Master_Nightly` / `Run Load_Finance_GL`: replaced by the dbt DAG and the scheduler; runs Load_Finance_GL.dtsx

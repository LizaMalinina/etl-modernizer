{{ config(severity='warn') }}

-- SSIS package Load_Fact_Sales, task "Load FactSales" wrote these rows to the file destination 'Reject file'.
-- In dbt they surface as a warning instead of a file nobody reads.

with erp_order_lines as (
    SELECT
      h.OrderID,
      l.LineNumber,
      h.OrderDate,
      h.CustomerID,
      l.ProductCode,
      l.Qty,
      l.UnitPrice,
      l.DiscountPct,
      COALESCE(h.CurrencyCode, 'EUR') AS CurrencyCode
    FROM {{ source('erp_dbo', 'OrderHeader') }} AS h
    INNER JOIN {{ source('erp_dbo', 'OrderLine') }} AS l
      ON l.OrderID = h.OrderID
    WHERE
      h.OrderDate >= (
        CURRENT_TIMESTAMP + INTERVAL (-7) DAY
      )
),

lookup_customer_key as (
    select
        p.*,
        r.CustomerKey as CustomerKey
    from erp_order_lines as p
    left join (
        SELECT
          CustomerKey,
          CustomerID
        FROM {{ ref('dim_customer') }}
        WHERE
          IsCurrent = 1
    ) as r
        on p.CustomerID = r.CustomerID
),

lookup_product_key as (
    select
        p.*,
        r.ProductKey as ProductKey
    from lookup_customer_key as p
    left join (
        SELECT
          ProductKey,
          ProductCode
        FROM {{ ref('dim_product') }}
    ) as r
        on p.ProductCode = r.ProductCode
),

amounts as (
    select
        *,
        Qty * UnitPrice * (1 - DiscountPct / 100) as NetAmount,
        CAST((YEAR(OrderDate) * 10000 + MONTH(OrderDate) * 100 + DAY(OrderDate)) AS INT) as OrderDateKey
    from lookup_product_key
),

valid_rows_rejects as (
    select *
    from amounts
    where (CustomerKey IS NULL) OR (ProductKey IS NULL)
)

select *
from valid_rows_rejects

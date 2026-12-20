{% snapshot dim_customer_snapshot %}
{{ config(target_schema='snapshots', unique_key='CustomerID', strategy='check', check_cols=['Segment', 'CountryName', 'Region']) }}

-- Type 2 history for dim_customer. SSIS tracked history on: Segment, CountryName, Region; overwrote: FullName, IsActive.
select * from {{ ref('dim_customer') }}

{% endsnapshot %}

"""Create tiny DuckDB stand-ins for the sample source systems so the generated
dbt project can actually be built end to end. Demo data only.

Usage: python tools/seed_demo.py <generated dbt project dir>
"""
import sys
from pathlib import Path

import duckdb

proj = Path(sys.argv[1]).resolve()
demo = proj / "demo"
demo.mkdir(parents=True, exist_ok=True)
for f in demo.glob("*.duckdb"):
    f.unlink()

DBS = {
    "ERP": """
        create schema dbo;
        create table dbo.Customer as select * from (values
          (1,'Mari ','Tamm','EE','A',timestamp '2026-11-01'),(2,'Jaan','Kask','EE','A',timestamp '2026-11-02'),
          (3,'Anna','Berg','FI','D',timestamp '2026-11-03'),(4,'Lars','Holm','SE','I',timestamp '2026-11-04'))
          t(CustomerID,FirstName,LastName,CountryCode,Status,ModifiedDate);
        create table dbo.Product as select * from (values ('P1','Diesel',10,1.10),('P2','Petrol 95',10,1.20),('P3','Coffee',20,0.40)) t(Code,Name,CategoryID,UnitCost);
        create table dbo.ProductCategory as select * from (values (10,'Fuel')) t(CategoryID,Name);
        create table dbo.OrderHeader as select * from (values
          (100,current_timestamp - interval 1 day,1,'EUR'),(101,current_timestamp - interval 2 day,2,NULL),
          (102,current_timestamp - interval 2 day,99,'EUR'),(103,current_timestamp - interval 30 day,1,'EUR'))
          t(OrderID,OrderDate,CustomerID,CurrencyCode);
        create table dbo.OrderLine as select * from (values (100,1,'P1',40,1.60,0),(100,2,'P3',2,2.50,10),(101,1,'P2',35,1.70,5),(102,1,'P1',20,1.60,0),(103,1,'P2',10,1.70,0))
          t(OrderID,LineNumber,ProductCode,Qty,UnitPrice,DiscountPct);
        create table dbo.GLEntry as select * from (values ('6000',202611,'CC1',120.50,'EUR'),('6000',202611,'CC2',80.00,'EUR'),('7000',202611,'CC1',-45.00,'EUR'),('6000',202610,'CC1',10.00,'EUR'))
          t(AccountCode,PeriodKey,CostCentre,Amount,CurrencyCode);
    """,
    "CRM": """
        create schema dbo;
        create table dbo.CustomerSegment as select * from (values (1,'Fleet',date '2026-01-01'),(2,'Retail',date '2026-01-01')) t(CustomerID,Segment,ValidFrom);
    """,
    "DWH": """
        create schema ref;
        create table ref.Country as select * from (values ('EE','Estonia','Baltics'),('FI','Finland','Nordics'),('SE','Sweden','Nordics')) t(CountryCode,CountryName,Region);
    """,
    "dev": """
        create schema landing;
        create table landing.ff_price_list as select * from (values ('P1','1.65','2026-12-01'),('P2','1.75','2026-12-01')) t(ProductCode,Price,ValidFrom);
    """,
}
for name, ddl in DBS.items():
    con = duckdb.connect(str(demo / f"{name}.duckdb"))
    con.execute(ddl)
    con.close()

(proj / "profiles.yml").write_text(f"""modernized:
  target: demo
  outputs:
    demo:
      type: duckdb
      path: {demo / 'dev.duckdb'}
      attach:
        - {{path: {demo / 'ERP.duckdb'}, alias: ERP, read_only: true}}
        - {{path: {demo / 'CRM.duckdb'}, alias: CRM, read_only: true}}
        - {{path: {demo / 'DWH.duckdb'}, alias: DWH, read_only: true}}
""")
print("seeded demo sources in", demo)

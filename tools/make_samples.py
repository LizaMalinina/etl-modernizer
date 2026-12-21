"""Generate the synthetic SSIS sample estate in samples/ssis.

These packages are hand-modelled on the SSIS 2012+ .dtsx XML layout so the
tool has something realistic to chew on in a demo. They are NOT real client
packages. Run:  python tools/make_samples.py
"""
from pathlib import Path
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr as qa

OUT = Path(__file__).resolve().parents[1] / "samples" / "ssis"
NS = 'xmlns:DTS="www.microsoft.com/SqlServer/Dts"'
MANAGED = "Microsoft.ManagedComponentHost"
ADONET = "Microsoft.SqlServer.Dts.Pipeline.DataReaderSourceAdapter, Microsoft.SqlServer.ADONETSrc, Version=15.0.0.0"
SCRIPT = "Microsoft.SqlServer.Dts.Pipeline.ScriptComponentHost, Microsoft.SqlServer.TxScript, Version=15.0.0.0"

CONNS = {
    "SRC_ERP": ("OLEDB", "Data Source=erp-sql01;Initial Catalog=ERP;Provider=SQLNCLI11.1;Integrated Security=SSPI;Auto Translate=False;"),
    "SRC_CRM": ("ADO.NET:System.Data.SqlClient.SqlConnection", "Data Source=crm-sql02;Initial Catalog=CRM;User ID=etl_reader;Encrypt=False;"),
    "DWH": ("OLEDB", "Data Source=dwh-sql01;Initial Catalog=DWH;Provider=MSOLEDBSQL19.1;Integrated Security=SSPI;Use Encryption for Data=Mandatory;Trust Server Certificate=False;"),
    "FF_PriceList": ("FLATFILE", r"D:\Import\PriceList_current.csv"),
    "FF_Rejects": ("FLATFILE", r"D:\Export\Rejects\FactSales_rejects.csv"),
    "FTP_Partner": ("FTP", "ftp.partner.example:21"),
    "SMTP_Ops": ("SMTP", "SmtpServer=mail.corp.example;UseWindowsAuthentication=False;EnableSsl=False;"),
}


def guid(name):
    import hashlib
    h = hashlib.md5(name.encode()).hexdigest().upper()
    return "{%s-%s-%s-%s-%s}" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:])


def conn_xml(name):
    kind, cs = CONNS[name]
    return f"""    <DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[{name}]" DTS:CreationName={qa(kind)} DTS:DTSID="{guid(name)}" DTS:ObjectName="{name}">
      <DTS:ObjectData>
        <DTS:ConnectionManager DTS:ConnectionString={qa(cs)} />
      </DTS:ObjectData>
    </DTS:ConnectionManager>"""


def props(d):
    return "".join(f'<property name="{k}" dataType="System.String">{escape(str(v))}</property>' for k, v in d.items())


def comp(df, name, cls, p=None, conn=None, incols=None, outputs=None, user_type=None):
    """incols: list of (name, {props}); outputs: list of (out_name, {props}, [(col, dtype, {props})])"""
    ref = f"Package\\{df}\\{name}"
    p = dict(p or {})
    if user_type:
        p["UserComponentTypeName"] = user_type
    x = [f'<component refId={qa(ref)} componentClassID="{cls}" name={qa(name)}>', f"<properties>{props(p)}</properties>"]
    if conn:
        cm = f"Package.ConnectionManagers[{conn}]"
        x.append(f'<connections><connection refId={qa(ref + ".Connections[OleDbConnection]")} connectionManagerID="{cm}" connectionManagerRefId="{cm}" name="OleDbConnection" /></connections>')
    if incols is not None:
        cols = "".join(
            f'<inputColumn refId={qa(f"{ref}.Inputs[Input].Columns[{c}]")} cachedName="{c}" lineageId={qa(f"upstream.Columns[{c}]")}><properties>{props(cp)}</properties></inputColumn>'
            for c, cp in incols)
        x.append(f'<inputs><input refId={qa(ref + ".Inputs[Input]")} name="Input"><inputColumns>{cols}</inputColumns></input></inputs>')
    outs = []
    for oname, oprops, ocols in outputs or [("Output", {}, [])]:
        cols = "".join(
            f'<outputColumn refId={qa(f"{ref}.Outputs[{oname}].Columns[{c}]")} name="{c}" dataType="{dt}"><properties>{props(cp)}</properties></outputColumn>'
            for c, dt, cp in ocols)
        disp = ' errorRowDisposition="IgnoreFailure"' if cls == "Microsoft.Lookup" else ""
        outs.append(f'<output refId={qa(f"{ref}.Outputs[{oname}]")} name="{oname}"{disp}><properties>{props(oprops)}</properties><outputColumns>{cols}</outputColumns></output>')
    x.append(f"<outputs>{''.join(outs)}</outputs></component>")
    return "\n            ".join(x)


def path(df, a, b, out="Output"):
    # built in steps: a backslash inside an f-string expression needs Python 3.12
    base = "Package\\" + df
    ref = qa(f"{base}.Paths[{a} to {b}]")
    start = qa(f"{base}\\{a}.Outputs[{out}]")
    end = qa(f"{base}\\{b}.Inputs[Input]")
    return f'<path refId={ref} name="{out}" startId={start} endId={end} />'


def dataflow(name, comps, paths, prefix="Package"):
    return f"""    <DTS:Executable DTS:refId={qa(prefix + chr(92) + name)} DTS:CreationName="Microsoft.Pipeline" DTS:ExecutableType="Microsoft.Pipeline" DTS:ObjectName={qa(name)}>
      <DTS:ObjectData>
        <pipeline version="1">
          <components>
            {chr(10).join('            ' + c for c in comps).strip()}
          </components>
          <paths>
            {chr(10).join('            ' + p for p in paths).strip()}
          </paths>
        </pipeline>
      </DTS:ObjectData>
    </DTS:Executable>"""


def sql_task(name, conn, sql):
    return f"""    <DTS:Executable DTS:refId={qa("Package" + chr(92) + name)} DTS:CreationName="Microsoft.ExecuteSQLTask" DTS:ExecutableType="Microsoft.ExecuteSQLTask" DTS:ObjectName={qa(name)}>
      <DTS:ObjectData>
        <SQLTask:SqlTaskData xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask" SQLTask:Connection="{guid(conn)}" SQLTask:SqlStatementSource={qa(sql)} />
      </DTS:ObjectData>
    </DTS:Executable>"""


def generic(name, etype, inner=""):
    return f"""    <DTS:Executable DTS:refId={qa("Package" + chr(92) + name)} DTS:CreationName="{etype}" DTS:ExecutableType="{etype}" DTS:ObjectName={qa(name)}>
      {inner}
    </DTS:Executable>"""


def package(name, conns, execs, order):
    pcs = "\n".join(
        f'    <DTS:PrecedenceConstraint DTS:refId="Package.PrecedenceConstraints[Constraint {i}]" DTS:From={qa("Package" + chr(92) + a)} DTS:To={qa("Package" + chr(92) + b)} DTS:ObjectName="Constraint {i}" />'
        for i, (a, b) in enumerate(order, 1))
    xml = f"""<?xml version="1.0"?>
<DTS:Executable {NS} DTS:refId="Package" DTS:CreationName="Microsoft.Package" DTS:ExecutableType="Microsoft.Package" DTS:ObjectName="{name}" DTS:DTSID="{guid(name)}" DTS:LastModifiedProductVersion="15.0.2000.180" DTS:VersionBuild="42">
  <DTS:ConnectionManagers>
{chr(10).join(conn_xml(c) for c in conns)}
  </DTS:ConnectionManagers>
  <DTS:Executables>
{chr(10).join(execs)}
  </DTS:Executables>
  <DTS:PrecedenceConstraints>
{pcs}
  </DTS:PrecedenceConstraints>
</DTS:Executable>
"""
    (OUT / f"{name}.dtsx").write_text(xml, encoding="utf-8", newline="\n")


def cols(*names, dt="wstr"):
    return [(n, dt, {}) for n in names]


def agg_ref(df, c, col):
    return "#{Package\\%s\\%s.Inputs[Input].Columns[%s]}" % (df, c, col)


def main():
    OUT.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- 1
    df1, df2, df3 = "Stage customers", "Stage CRM segments", "Load DimCustomer"
    package("Load_Dim_Customer", ["SRC_ERP", "SRC_CRM", "DWH"], [
        sql_task("Truncate staging", "DWH", "TRUNCATE TABLE stg.Customer; TRUNCATE TABLE stg.CustomerSegment;"),
        dataflow(df1, [
            comp(df1, "ERP Customer", "Microsoft.OLEDBSource", {"AccessMode": 0, "OpenRowset": "[dbo].[Customer]"}, "SRC_ERP",
                 outputs=[("Output", {}, cols("CustomerID", "FirstName", "LastName", "CountryCode", "Status", "ModifiedDate"))]),
            comp(df1, "stg Customer", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[stg].[Customer]"}, "DWH", incols=[]),
        ], [path(df1, "ERP Customer", "stg Customer")]),
        dataflow(df2, [
            comp(df2, "CRM Segments", MANAGED, {"AccessMode": 0, "TableOrViewName": '"dbo"."CustomerSegment"'}, "SRC_CRM", user_type=ADONET,
                 outputs=[("Output", {}, cols("CustomerID", "Segment", "ValidFrom"))]),
            comp(df2, "stg CustomerSegment", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[stg].[CustomerSegment]"}, "DWH", incols=[]),
        ], [path(df2, "CRM Segments", "stg CustomerSegment")]),
        dataflow(df3, [
            comp(df3, "Staged customers", "Microsoft.OLEDBSource", {
                "AccessMode": 2,
                "SqlCommand": "SELECT c.CustomerID, c.FirstName, c.LastName, c.CountryCode, c.Status, s.Segment\nFROM stg.Customer c\nLEFT JOIN stg.CustomerSegment s ON s.CustomerID = c.CustomerID\nWHERE c.Status <> 'D'"}, "DWH",
                 outputs=[("Output", {}, cols("CustomerID", "FirstName", "LastName", "CountryCode", "Status", "Segment"))]),
            comp(df3, "Derive names", "Microsoft.DerivedColumn", incols=[("FirstName", {}), ("LastName", {}), ("Status", {})], outputs=[("Output", {}, [
                ("FullName", "wstr", {"FriendlyExpression": 'TRIM(FirstName) + " " + TRIM(LastName)'}),
                ("IsActive", "i4", {"FriendlyExpression": 'Status == "A" ? 1 : 0'})])]),
            comp(df3, "Lookup country", "Microsoft.Lookup", {"SqlCommand": "SELECT CountryCode, CountryName, Region FROM ref.Country", "NoMatchBehavior": 0}, "DWH",
                 incols=[("CountryCode", {"JoinToReferenceColumn": "CountryCode"})],
                 outputs=[("Output", {}, [("CountryName", "wstr", {"CopyFromReferenceColumn": "CountryName"}), ("Region", "wstr", {"CopyFromReferenceColumn": "Region"})])]),
            comp(df3, "SCD DimCustomer", "Microsoft.SCD", {"SqlCommand": "SELECT * FROM [dw].[DimCustomer]"}, "DWH", incols=[
                ("CustomerID", {"ColumnType": 1}), ("FullName", {"ColumnType": 2}), ("IsActive", {"ColumnType": 2}),
                ("Segment", {"ColumnType": 3}), ("CountryName", {"ColumnType": 3}), ("Region", {"ColumnType": 3})]),
            comp(df3, "DimCustomer", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[dw].[DimCustomer]"}, "DWH", incols=[]),
        ], [path(df3, "Staged customers", "Derive names"), path(df3, "Derive names", "Lookup country"),
            path(df3, "Lookup country", "SCD DimCustomer"), path(df3, "SCD DimCustomer", "DimCustomer")]),
    ], [("Truncate staging", df1), ("Truncate staging", df2), (df1, df3), (df2, df3)])

    # ---------------------------------------------------------------- 2
    d1, d2 = "Stage products", "Stage product categories"
    package("Load_Dim_Product", ["SRC_ERP", "DWH"], [
        dataflow(d1, [
            comp(d1, "ERP Product", "Microsoft.OLEDBSource", {"AccessMode": 0, "OpenRowset": "[dbo].[Product]"}, "SRC_ERP",
                 outputs=[("Output", {}, cols("Code", "Name", "CategoryID", "UnitCost"))]),
            comp(d1, "stg Product", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[stg].[Product]"}, "DWH", incols=[]),
        ], [path(d1, "ERP Product", "stg Product")]),
        dataflow(d2, [
            comp(d2, "ERP ProductCategory", "Microsoft.OLEDBSource", {"AccessMode": 0, "OpenRowset": "[dbo].[ProductCategory]"}, "SRC_ERP",
                 outputs=[("Output", {}, cols("CategoryID", "Name"))]),
            comp(d2, "stg ProductCategory", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[stg].[ProductCategory]"}, "DWH", incols=[]),
        ], [path(d2, "ERP ProductCategory", "stg ProductCategory")]),
        sql_task("Insert new products", "DWH",
                 "INSERT INTO dw.DimProduct (ProductCode, ProductName, Category, UnitCost)\n"
                 "SELECT p.Code, p.Name, ISNULL(c.Name, 'Unknown'), p.UnitCost\nFROM stg.Product p\n"
                 "LEFT JOIN stg.ProductCategory c ON c.CategoryID = p.CategoryID\n"
                 "WHERE NOT EXISTS (SELECT 1 FROM dw.DimProduct d WHERE d.ProductCode = p.Code)"),
    ], [(d1, "Insert new products"), (d2, "Insert new products")])

    # ---------------------------------------------------------------- 3
    f1, f2 = "Load FactSales", "Load price list"
    loop = generic("For each price list file", "STOCK:FOREACHLOOP", "<DTS:Executables>\n" + dataflow(f2, [
        comp(f2, "Price list file", "Microsoft.FlatFileSource", {}, "FF_PriceList", outputs=[("Output", {}, cols("ProductCode", "Price", "ValidFrom"))]),
        comp(f2, "Convert types", "Microsoft.DataConvert", incols=[("Price", {})], outputs=[("Output", {}, [
            ("PriceNum", "numeric", {"SourceInputColumnLineageID": agg_ref(f2, "Convert types", "Price")})])]),
        comp(f2, "stg PriceList", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[stg].[PriceList]"}, "DWH", incols=[]),
    ], [path(f2, "Price list file", "Convert types"), path(f2, "Convert types", "stg PriceList")],
        prefix="Package\\For each price list file") + "\n      </DTS:Executables>")
    package("Load_Fact_Sales", ["SRC_ERP", "DWH", "FF_PriceList", "FF_Rejects"], [
        dataflow(f1, [
            comp(f1, "ERP order lines", "Microsoft.OLEDBSource", {"AccessMode": 2, "SqlCommand":
                 "SELECT h.OrderID, l.LineNumber, h.OrderDate, h.CustomerID, l.ProductCode, l.Qty, l.UnitPrice, l.DiscountPct,\n"
                 "       ISNULL(h.CurrencyCode, 'EUR') AS CurrencyCode\nFROM dbo.OrderHeader h\n"
                 "INNER JOIN dbo.OrderLine l ON l.OrderID = h.OrderID\nWHERE h.OrderDate >= DATEADD(day, -7, GETDATE())"}, "SRC_ERP",
                 outputs=[("Output", {}, cols("OrderID", "LineNumber", "OrderDate", "CustomerID", "ProductCode", "Qty", "UnitPrice", "DiscountPct", "CurrencyCode"))]),
            comp(f1, "Lookup customer key", "Microsoft.Lookup", {"SqlCommand": "SELECT CustomerKey, CustomerID FROM dw.DimCustomer WHERE IsCurrent = 1", "NoMatchBehavior": 0}, "DWH",
                 incols=[("CustomerID", {"JoinToReferenceColumn": "CustomerID"})],
                 outputs=[("Output", {}, [("CustomerKey", "i4", {"CopyFromReferenceColumn": "CustomerKey"})])]),
            comp(f1, "Lookup product key", "Microsoft.Lookup", {"SqlCommand": "SELECT ProductKey, ProductCode FROM dw.DimProduct", "NoMatchBehavior": 0}, "DWH",
                 incols=[("ProductCode", {"JoinToReferenceColumn": "ProductCode"})],
                 outputs=[("Output", {}, [("ProductKey", "i4", {"CopyFromReferenceColumn": "ProductKey"})])]),
            comp(f1, "Amounts", "Microsoft.DerivedColumn", incols=[("Qty", {}), ("UnitPrice", {}), ("DiscountPct", {}), ("OrderDate", {})], outputs=[("Output", {}, [
                ("NetAmount", "numeric", {"FriendlyExpression": "Qty * UnitPrice * (1 - DiscountPct / 100)"}),
                ("OrderDateKey", "i4", {"FriendlyExpression": "(DT_I4)(YEAR(OrderDate) * 10000 + MONTH(OrderDate) * 100 + DAY(OrderDate))"})])]),
            comp(f1, "Valid rows", "Microsoft.ConditionalSplit", incols=[("CustomerKey", {}), ("ProductKey", {})], outputs=[
                ("Rejects", {"FriendlyExpression": "ISNULL(CustomerKey) || ISNULL(ProductKey)", "EvaluationOrder": 0}, []),
                ("Valid", {"IsDefaultOut": "true"}, [])]),
            comp(f1, "FactSales", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[dw].[FactSales]"}, "DWH", incols=[]),
            comp(f1, "Reject file", "Microsoft.FlatFileDestination", {}, "FF_Rejects", incols=[]),
        ], [path(f1, "ERP order lines", "Lookup customer key"), path(f1, "Lookup customer key", "Lookup product key"),
            path(f1, "Lookup product key", "Amounts"), path(f1, "Amounts", "Valid rows"),
            path(f1, "Valid rows", "FactSales", "Valid"), path(f1, "Valid rows", "Reject file", "Rejects")]),
        sql_task("Refresh daily sales mart", "DWH",
                 "MERGE mart.SalesDaily AS t\nUSING (SELECT OrderDateKey, ProductKey, SUM(Qty) AS Qty, SUM(NetAmount) AS NetAmount\n"
                 "       FROM dw.FactSales GROUP BY OrderDateKey, ProductKey) AS s\n"
                 "ON t.OrderDateKey = s.OrderDateKey AND t.ProductKey = s.ProductKey\n"
                 "WHEN MATCHED THEN UPDATE SET t.Qty = s.Qty, t.NetAmount = s.NetAmount\n"
                 "WHEN NOT MATCHED THEN INSERT (OrderDateKey, ProductKey, Qty, NetAmount) VALUES (s.OrderDateKey, s.ProductKey, s.Qty, s.NetAmount);"),
        loop,
    ], [(f1, "Refresh daily sales mart")])

    # ---------------------------------------------------------------- 4
    g1 = "Load GL balances"
    cs_code = "\n".join(["using System;", "using System.Net;", "public void Main() {",
                         '  var xml = new WebClient().DownloadString("https://fx.example/daily.xml");'] +
                        [f"  // parse and upsert rate {i}" for i in range(60)] + ["  Dts.TaskResult = (int)ScriptResults.Success;", "}"])
    script_task = generic("Fetch FX rates from API", "Microsoft.ScriptTask",
                          f'<DTS:ObjectData><ScriptProject Name="ST_fx" VSTAMajorVersion="16" Language="CSharp"><ProjectItem Name="ScriptMain.cs" Encoding="UTF8"><![CDATA[{cs_code}]]></ProjectItem></ScriptProject></DTS:ObjectData>')
    alloc = "\n".join(["public override void Input0_ProcessInputRow(Input0Buffer Row) {"] +
                      [f"  if (Row.AccountCode.StartsWith(\"{60 + i}\")) Row.Amount = Row.Amount * 0.{i + 1}m;" for i in range(35)] + ["}"])
    package("Load_Finance_GL", ["SRC_ERP", "DWH", "SMTP_Ops"], [
        script_task,
        sql_task("Rebuild GL staging", "DWH", "EXEC dbo.usp_RebuildGLStaging @PeriodKey = ?"),
        dataflow(g1, [
            comp(g1, "ERP GL entries", "Microsoft.OLEDBSource", {"AccessMode": 2, "SqlCommand":
                 "SELECT e.AccountCode, e.PeriodKey, e.CostCentre, e.Amount, e.CurrencyCode\nFROM dbo.GLEntry e\nWHERE e.PeriodKey = ?"}, "SRC_ERP",
                 outputs=[("Output", {}, cols("AccountCode", "PeriodKey", "CostCentre", "Amount", "CurrencyCode"))]),
            comp(g1, "Apply allocation rules", MANAGED, {"SourceCode": alloc}, incols=[("AccountCode", {}), ("Amount", {})], user_type=SCRIPT),
            comp(g1, "Sum by account and period", "Microsoft.Aggregate", incols=[("AccountCode", {}), ("PeriodKey", {}), ("Amount", {})], outputs=[("Output", {}, [
                ("AccountCode", "wstr", {"AggregationType": 0, "AggregationColumnId": agg_ref(g1, "Sum by account and period", "AccountCode")}),
                ("PeriodKey", "i4", {"AggregationType": 0, "AggregationColumnId": agg_ref(g1, "Sum by account and period", "PeriodKey")}),
                ("Amount", "numeric", {"AggregationType": 4, "AggregationColumnId": agg_ref(g1, "Sum by account and period", "Amount")})])]),
            comp(g1, "FactGLBalance", "Microsoft.OLEDBDestination", {"AccessMode": 3, "OpenRowset": "[dw].[FactGLBalance]"}, "DWH", incols=[]),
        ], [path(g1, "ERP GL entries", "Apply allocation rules"), path(g1, "Apply allocation rules", "Sum by account and period"),
            path(g1, "Sum by account and period", "FactGLBalance")]),
        sql_task("Flag closed periods", "DWH", "UPDATE dw.DimPeriod SET IsClosed = 1 WHERE PeriodEnd < DATEADD(month, -1, GETDATE())"),
        generic("Mail on completion", "Microsoft.SendMailTask"),
    ], [("Fetch FX rates from API", "Rebuild GL staging"), ("Rebuild GL staging", g1), (g1, "Flag closed periods"), ("Flag closed periods", "Mail on completion")])

    # ---------------------------------------------------------------- 5
    def ep(n):
        return generic(f"Run {n}", "Microsoft.ExecutePackageTask",
                       f"<DTS:ObjectData><ExecutePackageTask><UseProjectReference>True</UseProjectReference><PackageName>{n}.dtsx</PackageName></ExecutePackageTask></DTS:ObjectData>")
    package("Master_Nightly", ["FTP_Partner"], [
        generic("Download partner files", "Microsoft.FtpTask"),
        ep("Load_Dim_Customer"), ep("Load_Dim_Product"), ep("Load_Fact_Sales"), ep("Load_Finance_GL"),
    ], [("Download partner files", "Run Load_Dim_Customer"), ("Download partner files", "Run Load_Dim_Product"),
        ("Run Load_Dim_Customer", "Run Load_Fact_Sales"), ("Run Load_Dim_Product", "Run Load_Fact_Sales"),
        ("Run Load_Fact_Sales", "Run Load_Finance_GL")])
    print("wrote", len(list(OUT.glob("*.dtsx"))), "packages to", OUT)


if __name__ == "__main__":
    main()

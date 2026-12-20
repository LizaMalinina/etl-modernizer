# Real SSIS packages used as test fixtures

These files were written by other people and are redistributed here under the
MIT licence of the repository they come from. Each folder contains that
repository's licence file. Paths below the folder are the original paths.

| Folder | Repository | Commit | Licence |
|---|---|---|---|
| `sql-server-samples/` | https://github.com/microsoft/sql-server-samples | `f0c567a6bd948c94685f3b7fbe6fedbebfe1c883` | MIT (`LICENSE.txt`), Copyright (c) Microsoft Corporation |
| `ssis-2017-cookbook/` | https://github.com/PacktPublishing/SQL-Server-2017-Integration-Services-Cookbook | `de3ca78b4c3078068afba192020b5841b974daa3` | MIT (`LICENSE`), Copyright (c) 2017 Packt |
| `etl-with-azure-cookbook/` | https://github.com/PacktPublishing/ETL-with-Azure-Cookbook | `1f84f01d8a71a5a7a0992115dedf174b184403fc` | MIT (`LICENSE`), Copyright (c) 2020 Packt |
| `azure-data-engineering-cookbook/` | https://github.com/PacktPublishing/Azure-Data-Engineering-Cookbook | `1291f97df2ed4ee6c22e09a04fcfc69ea0f845b7` | MIT (`LICENSE`), Copyright (c) 2020 Packt |

## Changes made to the files

- In `CopyFiles.dtsx` and `BDC_Load.dtsx`, encrypted credential values
  (Windows DPAPI blobs) were replaced with the text `REDACTED`.
- `Staging_BDC_Oledb.conmgr`, which sits next to `BDC_Load.dtsx` in the source
  repository, was left out because it carries an encrypted password.

Nothing else was changed.

## Why these files

Each one contains something the tool had not seen in its synthetic samples.
`tests/test_real_packages.py` states what is checked per file.

| File | What it exercises |
|---|---|
| `DailyETLMain.dtsx` | 94 tasks, project connection managers, stored procedures as data flow sources, column names with spaces, Expression tasks |
| `StgOrderProvenance.dtsx` | package format 6 (components identified by GUID, `SSIS.Pipeline.3`), tasks in event handlers, conditional precedence constraint |
| `StgAddress.dtsx` | derived column that replaces a column in place |
| `LookupCache.dtsx` | Cache Transform and a lookup against a cache connection |
| `CascadingLookup.dtsx` | lookups that redirect unmatched rows to the no-match output |
| `LookupExpression.dtsx` | lookup query set by a property expression at run time |
| `DataProfiling.dtsx` | Data Profiling task |
| `DataMatching.dtsx` | Fuzzy Lookup |
| `TermExtractionLookup.dtsx` | Term Extraction and Term Lookup |
| `SplitData.dtsx` | Percentage Sampling |
| `DataMining.dtsx` | Data Mining Query |
| `RegExValidation.dtsx` | custom (in-house) pipeline component |
| `SecureFtpTask.dtsx` | custom (in-house) control flow task with property expressions |
| `BDC_Load.dtsx` | Execute Process task, stored procedure source |
| `CopyFiles.dtsx` | Azure Blob source and destination |

`sql-server-samples/procedures/` holds the 29 stored procedures of the two
WideWorldImporters `Integration` schemas (from `wwi-ssdt` and `wwi-dw-ssdt` in
the same repository and commit, unchanged). The daily ETL package calls them;
they are used to test procedure sizing.

The full corpus (137 files) is not committed. `tools/fetch_real_packages.py`
downloads it at the commits above.

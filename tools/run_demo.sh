#!/usr/bin/env bash
# End-to-end demo: assess the sample estate, then prove the generated project runs.
set -euo pipefail
cd "$(dirname "$0")/.."
python tools/make_samples.py
# 1) the deliverable a client would get, targeting Microsoft Fabric
modernizer assess samples/ssis --out out --target fabric --effort effort.yml \
  --data-lifetime samples/crypto/data_lifetime.yml --title "SSIS migration assessment: sample estate"
# 2) the same estate generated for DuckDB and actually built against tiny stand-in sources
modernizer assess samples/ssis --out demo_run --target duckdb --effort effort.yml \
  --data-lifetime samples/crypto/data_lifetime.yml > /dev/null
python tools/seed_demo.py demo_run/dbt_project
(cd demo_run/dbt_project && dbt build --profiles-dir . --vars '{fct_gl_balance__param_1: 202611}')
echo "Open out/report.html"

"""Render the assessment as one self-contained HTML page."""
from __future__ import annotations

import os
from datetime import date, datetime, timezone

from jinja2 import Template

from .assess import lineage_svg

TEMPLATE = Template(r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>
<style>
:root{--ink:#14202b;--mute:#5b6b7a;--line:#dde3ea;--bg:#f6f8fa;--card:#fff;--auto:#1f8a5b;--review:#c98a12;--manual:#c2413b;--out:#5a6fd6;--accent:#0b5cad}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
main{max-width:1080px;margin:0 auto;padding:32px 20px 60px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 10px}p{margin:6px 0}.sub{color:var(--mute)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:22px 0}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi b{display:block;font-size:26px;line-height:1.2}.kpi span{color:var(--mute);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;overflow-x:auto}
.bar{display:flex;height:26px;border-radius:6px;overflow:hidden;margin:10px 0 6px}.bar div{color:#fff;font-size:12px;font-weight:600;display:flex;align-items:center;justify-content:center;min-width:0}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;color:var(--mute)}.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
table{border-collapse:collapse;width:100%;font-size:13.5px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute);white-space:nowrap}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:600;color:#fff;white-space:nowrap}
.auto{background:var(--auto)}.review{background:var(--review)}.manual{background:var(--manual)}.out{background:var(--out)}.grey{background:#8795a3}
.P0{background:#8f1d1d}.P1{background:var(--manual)}.P2,.P2q{background:var(--review)}.P3{background:#8795a3}.OK{background:var(--auto)}.na{background:#b9c2cc}
.note{border-left:4px solid var(--accent);background:#eef5fc;padding:10px 14px;border-radius:0 8px 8px 0;margin:12px 0;font-size:14px}
code{font:12.5px ui-monospace,Menlo,Consolas,monospace}
ul{margin:6px 0;padding-left:20px}footer{margin-top:40px;color:var(--mute);font-size:12.5px}
</style></head><body><main>
<h1>{{ title }}</h1>
<p class="sub">{{ t.packages }} SSIS packages assessed on {{ today }} · target platform: {{ dialect }} with dbt</p>

<div class="kpis">
  <div class="kpi"><b>{{ t.packages }}</b><span>packages · {{ t.tasks }} tasks · {{ t.components }} data-flow components</span></div>
  <div class="kpi"><b>{{ t.models }}</b><span>dbt models drafted automatically</span></div>
  <div class="kpi"><b>{{ t.pct_auto + t.pct_review }}%</b><span>of complexity converted to draft code</span></div>
  <div class="kpi"><b>{{ t.days_low|round|int }}–{{ t.days_high|round|int }} days</b><span>estimated migration effort</span></div>
  <div class="kpi"><b>{{ t.saving_pct }}%</b><span>less effort than a manual rewrite (model estimate)</span></div>
</div>

<h2>How much converts by itself</h2>
<div class="card">
  <div class="bar">
    <div class="auto" style="width:{{ t.pct_auto }}%">{{ t.pct_auto }}%</div><div class="review" style="width:{{ t.pct_review }}%">{{ t.pct_review }}%</div>
    <div class="manual" style="width:{{ t.pct_manual }}%">{{ t.pct_manual }}%</div><div class="out" style="width:{{ t.pct_outside_dbt }}%">{{ t.pct_outside_dbt }}%</div>
  </div>
  <div class="legend">
    <span><i class="dot auto"></i>Converted automatically</span><span><i class="dot review"></i>Converted, needs a person to check the logic</span>
    <span><i class="dot manual"></i>Manual work (custom code, procedures)</span><span><i class="dot out"></i>Moves to ingestion or the scheduler, not dbt</span>
  </div>
  <p class="sub" style="margin-top:10px">Shares are of complexity points, not of package count. One script task outweighs several simple loads.</p>
</div>

<h2>Packages and migration order</h2>
<div class="card"><table>
<tr><th>Package</th><th>Wave</th><th>Size</th><th class="n">Tasks</th><th class="n">Points</th><th class="n">Est. hours</th><th>Depends on</th></tr>
{% for p in packages %}<tr><td><b>{{ p.package }}</b></td><td>{{ p.wave if p.wave else 'scheduler' }}</td>
<td><span class="tag {{ {'simple':'auto','medium':'review','complex':'manual'}[p.band] }}">{{ p.band }}</span></td>
<td class="n">{{ p.tasks }}</td><td class="n">{{ p.points }}</td><td class="n">{{ p.hours }}</td><td>{{ p.depends_on|join(', ') or '–' }}</td></tr>{% endfor %}
</table>
<p class="sub" style="margin-top:10px">A wave can start once the waves before it are live, because its packages read tables those waves produce.
{% if orchestrators %}{{ orchestrators|join(', ') }} only schedules other packages: it is replaced by the dbt dependency graph plus a scheduler.{% endif %}</p></div>

<h2>Where the manual work is</h2>
<div class="card">{% if hotspots %}<table>
<tr><th>Package</th><th>Task</th><th>Item</th><th class="n">Points</th><th>Why it cannot be generated</th></tr>
{% for h in hotspots %}<tr><td>{{ h.package }}</td><td>{{ h.task }}</td><td>{{ h.item }}</td><td class="n">{{ h.points }}</td><td>{{ h.note }}</td></tr>{% endfor %}
</table>{% else %}<p>Nothing in this estate needs a manual rewrite.</p>{% endif %}</div>

<h2>Table lineage</h2>
<div class="card">{{ lineage|safe }}
<p class="sub" style="margin-top:8px">Read left to right: source systems, staging, warehouse, marts. Colour marks the database a table lives in.</p></div>

<h2>Draft dbt models</h2>
<div class="card"><table>
<tr><th>Model</th><th>Replaces table</th><th>From package / task</th><th>Status</th><th>Open points</th></tr>
{% for m in models %}<tr><td><code>{{ m.folder }}/{{ m.name }}</code></td><td>{{ m.table }}</td><td>{{ m.package }} / {{ m.task }}</td>
<td><span class="tag {{ ['auto','review','manual'][m.rank] }}">{{ ['auto','review','manual'][m.rank] }}</span></td><td class="n">{{ m.notes|length }}</td></tr>{% endfor %}
</table>
<p class="sub" style="margin-top:10px">Also generated: {{ n_sources }} source definitions, {{ n_tests }} data tests, {{ n_snapshots }} snapshot(s) for slowly changing dimensions,
{{ n_singular }} warning test(s) replacing reject files. Details per model are in <code>MIGRATION_NOTES.md</code> inside the generated project.</p></div>

{% if crypto %}
<h2>Cryptographic dependencies of the data platform</h2>
<div class="note">What protects this data in transit, and how urgent is a change? Priority combines the weakness found with how many years the data must stay
confidential. P0 is a problem today, with or without quantum computers. P1 means recorded traffic would still be sensitive when it becomes decryptable.</div>
<div class="card"><table>
<tr><th>Priority</th><th>Connection</th><th>Type</th><th>Endpoint</th><th>Data</th><th class="n">Years</th><th>Finding</th></tr>
{% for c in crypto %}<tr><td><span class="tag {{ c.priority|replace('?','q')|replace('n/a','na') }}">{{ c.priority }}</span></td><td><b>{{ c.asset }}</b><br><span class="sub">{{ c.evidence }}</span></td>
<td>{{ c.kind }}</td><td>{{ c.endpoint }}{% if c.protocol %}<br><span class="sub">{{ c.protocol }} · {{ c.key_exchange }}<br>{{ c.certificate }}</span>{% endif %}</td>
<td>{{ c.data }}</td><td class="n">{{ c.confidential_years if c.confidential_years is not none else '?' }}</td><td>{{ c.findings }}</td></tr>{% endfor %}
</table></div>
{% endif %}

<h2>Assumptions behind the numbers</h2>
<div class="card"><ul>
<li>Effort = complexity points × hours per point by conversion mode
({% for k, v in effort.hours_per_point.items() %}{{ k }} {{ v }}h{{ ', ' if not loop.last }}{% endfor %}),
plus {{ effort.hours_per_package_fixed }}h per package for reconciliation testing, plus {{ effort.project_overhead_pct }}% project overhead. Range is ±{{ effort.range_pct }}%.</li>
<li>The manual baseline assumes {{ effort.manual_baseline_hours_per_point }}h per point for everything. Both sets of rates are starting assumptions in <code>effort.yml</code>
and should be calibrated on the first two or three real migrations.</li>
<li>Stored procedures and script code are counted but not read: their bodies need a separate look.</li>
<li>Row volumes, run times and data quality are not visible in package files and are not part of this estimate.</li>
<li>Generated SQL is a draft. Every model carries a status and a TODO list; none should go live without reconciliation against the old table.</li>
</ul></div>
<footer>Generated by etl-modernizer. Static analysis of package files only; nothing was executed against source systems.</footer>
</main>
</body></html>
""", autoescape=True)  # names and notes come from the packages: they are text, never markup


NAMES = {"fabric": "Microsoft Fabric", "tsql": "SQL Server", "snowflake": "Snowflake", "databricks": "Databricks",
         "bigquery": "BigQuery", "postgres": "PostgreSQL", "duckdb": "DuckDB"}


def report_date():
    """The date printed on the report: today, or the day of SOURCE_DATE_EPOCH when it is set.

    The date is the only part of the output that does not follow from the input. Setting the
    variable (seconds since 1970, the reproducible-builds convention) makes two runs identical.
    """
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    return datetime.fromtimestamp(int(epoch), timezone.utc).date() if epoch.isdigit() else date.today()


def render(result, gen, crypto_rows, dialect, title="SSIS migration assessment"):
    n_tests = sum(len(m.tests) for m in gen.models)
    return TEMPLATE.render(
        title=title, today=report_date().isoformat(), dialect=NAMES.get(dialect, dialect), t=result["totals"], packages=result["packages"],
        orchestrators=result["orchestrators"], hotspots=result["hotspots"], lineage=lineage_svg(result["edges"]),
        models=sorted(gen.models, key=lambda m: (m.folder, m.name)), n_sources=sum(len(s["tables"]) for s in gen.sources.values()),
        n_tests=n_tests, n_snapshots=len(gen.snapshots), n_singular=len(gen.tests), crypto=crypto_rows, effort=result["effort"])

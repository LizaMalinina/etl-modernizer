"""Render the assessment for people: the HTML page, the lineage picture in it, and the Mermaid file."""
from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING

from jinja2 import Template

from . import sqlx

if TYPE_CHECKING:  # the report only reads these; importing them at run time would tie the modules together for nothing
    from .assess import Assessment, LineageEdge
    from .crypto import Row as CryptoRow
    from .dbtgen import Generator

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
<li>{% if procedures_sized %}Stored procedure calls were sized from the procedure source given with <code>--procedures</code>: a count of their statements by pattern, not a translation. Script code is counted but not read.{% else %}Stored procedures and script code are counted but not read: their bodies need a separate look.{% endif %}</li>
<li>Row volumes, run times and data quality are not visible in package files and are not part of this estimate.</li>
<li>Generated SQL is a draft. Every model carries a status and a TODO list; none should go live without reconciliation against the old table.</li>
</ul></div>
<footer>Generated by etl-modernizer. Static analysis of package files only; nothing was executed against source systems.</footer>
</main>
</body></html>
""", autoescape=True)  # names and notes come from the packages: they are text, never markup


NAMES = {"fabric": "Microsoft Fabric", "tsql": "SQL Server", "snowflake": "Snowflake", "databricks": "Databricks",
         "bigquery": "BigQuery", "postgres": "PostgreSQL", "duckdb": "DuckDB"}


def report_date() -> date:
    """The date printed on the report: today, or the day of SOURCE_DATE_EPOCH when it is set.

    The date is the only part of the output that does not follow from the input. Setting the
    variable (seconds since 1970, the reproducible-builds convention) makes two runs identical.
    """
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    return datetime.fromtimestamp(int(epoch), timezone.utc).date() if epoch.isdigit() else date.today()


def render(result: Assessment, gen: Generator, crypto_rows: Sequence[CryptoRow], dialect: str, title: str = "SSIS migration assessment") -> str:
    n_tests = sum(len(m.tests) for m in gen.models)
    return TEMPLATE.render(
        title=title, today=report_date().isoformat(), dialect=NAMES.get(dialect, dialect), t=result["totals"], packages=result["packages"],
        orchestrators=result["orchestrators"], hotspots=result["hotspots"], lineage=lineage_svg(result["edges"]),
        models=sorted(gen.models, key=lambda m: (m.folder, m.name)), n_sources=sum(len(s["tables"]) for s in gen.sources.values()),
        n_tests=n_tests, n_snapshots=len(gen.snapshots), n_singular=len(gen.tests), crypto=crypto_rows, effort=result["effort"],
        procedures_sized=any(i["kind"] in ("proc_dml", "proc_query", "proc_repeat") for i in result["items"]))


def mermaid(edges: Sequence[LineageEdge]) -> str:
    def nid(t: str) -> str:
        return re.sub(r"[^A-Za-z0-9]", "_", t)

    cats: defaultdict[str, set[str]] = defaultdict(set)
    for e in edges:
        for t in (e["src"], e["dst"]):
            cats[sqlx.TableId.parse(t).catalog].add(t)
    out = ["flowchart LR"]
    for cat, ts in sorted(cats.items()):
        out.append(f"  subgraph {nid(cat)}[{cat}]")
        out += [f'    {nid(t)}["{sqlx.TableId.parse(t).in_catalog}"]' for t in sorted(ts)]
        out.append("  end")
    seen = set()
    for e in edges:
        k = (e["src"], e["dst"])
        if k not in seen:
            seen.add(k)
            out.append(f"  {nid(e['src'])} --> {nid(e['dst'])}")
    return "\n".join(out)


PALETTE = ["#0b5cad", "#1f8a5b", "#8a5cd6", "#c98a12", "#5b6b7a", "#c2413b"]


def lineage_svg(edges: Sequence[LineageEdge]) -> str:
    """Layered left-to-right lineage as inline SVG (no external libraries, works offline)."""
    from html import escape
    pairs = sorted({(e["src"], e["dst"]) for e in edges if e["src"] != e["dst"]})
    nodes = sorted({n for p in pairs for n in p})
    if not nodes:
        return "<p>No table lineage found.</p>"
    ins = {n: [a for a, b in pairs if b == n] for n in nodes}
    depth: dict[str, int] = {}

    def d(n: str, stack: tuple[str, ...] = ()) -> int:
        if n in depth:
            return depth[n]
        if n in stack:
            return 0
        depth[n] = 1 + max((d(a, stack + (n,)) for a in ins[n]), default=-1)
        return depth[n]
    for n in nodes:
        d(n)
    cats = sorted({sqlx.TableId.parse(n).catalog for n in nodes})
    colour = {c: PALETTE[i % len(PALETTE)] for i, c in enumerate(cats)}
    cols: dict[int, list[str]] = {}
    for n in nodes:
        cols.setdefault(depth[n], []).append(n)
    w, h, gx, gy, top = 200, 40, 90, 12, 34
    pos: dict[str, tuple[int, int]] = {}
    order: dict[str, int] = {}
    for k in sorted(cols):
        # order by average position of parents to reduce crossings
        cols[k].sort(key=lambda n: (sum(order.get(a, 0) for a in ins[n]) / len(ins[n]) if ins[n] else 0, n))
        for i, n in enumerate(cols[k]):
            order[n] = i
            pos[n] = (k * (w + gx) + 4, top + i * (h + gy))
    width = (max(cols) + 1) * (w + gx) - gx + 8
    height = top + max(len(v) for v in cols.values()) * (h + gy) + 6
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" style="max-width:{width}px;min-width:{min(width, 760)}px" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Table lineage">']
    lx = 4
    for c in cats:
        out.append(f'<rect x="{lx}" y="6" width="11" height="11" rx="2" fill="{colour[c]}"/><text x="{lx + 16}" y="16" font-size="12" fill="#5b6b7a">{escape(c)}</text>')
        lx += 30 + 7 * len(c)
    for a, b in pairs:
        x1, y1 = pos[a][0] + w, pos[a][1] + h / 2
        x2, y2 = pos[b][0], pos[b][1] + h / 2
        m = (x1 + x2) / 2
        out.append(f'<path d="M{x1},{y1} C{m},{y1} {m},{y2} {x2},{y2}" fill="none" stroke="#9aa8b6" stroke-width="1.3"/>')
    for n in nodes:
        x, y = pos[n]
        cat, rest = sqlx.TableId.parse(n).catalog, sqlx.TableId.parse(n).in_catalog
        out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="#fff" stroke="{colour[cat]}" stroke-width="1.5"/>'
                   f'<rect x="{x}" y="{y}" width="5" height="{h}" rx="2" fill="{colour[cat]}"/>'
                   f'<text x="{x + 14}" y="{y + 17}" font-size="12.5" font-weight="600" fill="#14202b">{escape(rest)}</text>'
                   f'<text x="{x + 14}" y="{y + 32}" font-size="10.5" fill="#5b6b7a">{escape(cat)}</text>')
    out.append("</svg>")
    return "".join(out)

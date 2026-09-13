"""Internal dashboard: upload the weekly Softcon export, visualize the dues.

Runs LOCALLY only — the CSV holds client names, phones and balances (PII), so
this is not meant to be exposed to the internet. Reuses parse.py; no data logic
is duplicated here.

Run:  uvicorn app:app --reload      (then open http://127.0.0.1:8000)
"""
from __future__ import annotations
import os
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse

import parse

app = FastAPI(title="Aura Dues Dashboard")
DATA = Path("data/uploads")
DATA.mkdir(parents=True, exist_ok=True)

# --- aging + money helpers ---
AGING = [("Within term (≤90d)", 0, 90), ("91–180d", 91, 180),
         ("181–365d", 181, 365), ("Over 1 year (365d+)", 366, 10**9)]


inr = parse.inr  # shared with the calling agent; defined once in parse.py


def uploads() -> list[Path]:
    return sorted(DATA.glob("*.csv"), key=lambda p: p.stat().st_mtime)


def summarize(clients):
    callable_, manual = parse.split_callable(clients)
    nonpos = [c for c in clients if c.total_outst <= 0]
    owing = [c for c in clients if c.total_outst > 0]
    total = sum(c.total_outst for c in owing)
    # aging by outstanding ₹ and client count (by most-overdue bill)
    aging = []
    for label, lo, hi in AGING:
        grp = [c for c in owing if c.oldest_due_days is not None and lo <= c.oldest_due_days <= hi]
        aging.append({"label": label, "clients": len(grp),
                      "amount": sum(c.total_outst for c in grp)})
    unknown_age = [c for c in owing if c.oldest_due_days is None]
    top = sorted(owing, key=lambda c: c.total_outst, reverse=True)[:15]
    return {
        "n_clients": len(clients), "n_owing": len(owing),
        "n_callable": len(callable_), "n_manual": len(manual), "n_nonpos": len(nonpos),
        "n_bills": sum(c.bill_count for c in clients),
        "total": total, "aging": aging, "unknown_age": len(unknown_age),
        "top": top, "manual": manual, "owing": sorted(owing, key=lambda c: c.total_outst, reverse=True),
    }


def trend():
    """(labels, totals) of outstanding across all uploaded weeks."""
    labels, totals = [], []
    for p in uploads():
        try:
            cs = parse.parse(str(p))
        except Exception:
            continue
        labels.append(p.stem[:8])  # YYYYMMDD prefix
        totals.append(round(sum(c.total_outst for c in cs if c.total_outst > 0)))
    return labels, totals


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (DATA / f"{stamp}.csv").write_bytes(await file.read())
    return RedirectResponse("/", status_code=303)


@app.get("/manual.csv")
def manual_csv():
    ups = uploads()
    if not ups:
        return PlainTextResponse("no data")
    _, manual = parse.split_callable(parse.parse(str(ups[-1])))
    rows = ["name,phones,total_outstanding,bills,oldest_due_days"]
    for c in manual:
        rows.append(f'"{c.name}","{" / ".join(c.phones)}",{round(c.total_outst)},'
                    f'{c.bill_count},{c.oldest_due_days or ""}')
    return PlainTextResponse("\n".join(rows), media_type="text/csv")


@app.get("/", response_class=HTMLResponse)
def home():
    ups = uploads()
    if not ups:
        return _page(body='<div class="empty"><h1>Aura Dues Dashboard</h1>'
                     '<p>No data yet. Upload this week\'s Softcon export to begin.</p>'
                     + _upload_form() + "</div>")
    latest = ups[-1]
    s = summarize(parse.parse(str(latest)))
    tl, tt = trend()
    when = datetime.fromtimestamp(latest.stat().st_mtime).strftime("%d %b %Y, %H:%M")
    return _page(body=_dashboard(s, tl, tt, when, len(ups)))


# ------------------------- HTML (kept inline; one small tool) -------------------------
def _upload_form():
    return ('<form action="/upload" method="post" enctype="multipart/form-data" class="up">'
            '<input type="file" name="file" accept=".csv" required>'
            '<button type="submit">Upload weekly CSV</button></form>')


def _kpi(label, value, sub=""):
    return f'<div class="kpi"><div class="v">{value}</div><div class="l">{label}</div>' \
           f'{f"<div class=s>{sub}</div>" if sub else ""}</div>'


def _dashboard(s, tl, tt, when, n_uploads):
    kpis = "".join([
        _kpi("Total outstanding", f"₹{inr(s['total'])}"),
        _kpi("Clients owing", s["n_owing"], f"of {s['n_clients']} in file"),
        _kpi("Auto-callable", s["n_callable"], "have a mobile"),
        _kpi("Manual follow-up", s["n_manual"], "no/landline phone"),
        _kpi("Net-credit (skip)", s["n_nonpos"], "don't owe"),
        _kpi("Open bills", s["n_bills"]),
    ])
    aging_rows = "".join(
        f'<tr><td>{a["label"]}</td><td class=n>{a["clients"]}</td>'
        f'<td class=n>₹{inr(a["amount"])}</td></tr>' for a in s["aging"])
    if s["unknown_age"]:
        aging_rows += f'<tr><td>Unknown age</td><td class=n>{s["unknown_age"]}</td><td class=n>—</td></tr>'
    top_rows = "".join(
        f'<tr><td>{c.name}</td><td class=n>₹{inr(c.total_outst)}</td>'
        f'<td class=n>{c.bill_count}</td><td class=n>{c.oldest_due_days or "—"}</td>'
        f'<td><span class="tier {c.tone_tier}">{c.tone_tier}</span></td></tr>'
        for c in s["top"])
    manual_rows = "".join(
        f'<tr><td>{c.name}</td><td>{" / ".join(c.phones) or "<i>none</i>"}</td>'
        f'<td class=n>₹{inr(c.total_outst)}</td><td class=n>{c.bill_count}</td></tr>'
        for c in s["manual"])
    all_rows = "".join(
        f'<tr><td>{c.name}</td><td>{" / ".join(c.mobiles) or "—"}</td>'
        f'<td class=n>₹{inr(c.total_outst)}</td><td class=n>{c.bill_count}</td>'
        f'<td class=n>{c.oldest_due_days or "—"}</td>'
        f'<td>{"call" if c.callable else "manual"}</td></tr>' for c in s["owing"])

    import json
    aging_js = json.dumps([a["amount"] for a in s["aging"]])
    aging_lbl = json.dumps([a["label"] for a in s["aging"]])
    split_js = json.dumps([s["n_callable"], s["n_manual"], s["n_nonpos"]])
    trend_lbl, trend_val = json.dumps(tl), json.dumps(tt)

    return f"""
    <header><h1>Aura Dues Dashboard</h1>
      <div class="meta">Latest upload: <b>{when}</b> · {n_uploads} week(s) on file
        &nbsp; {_upload_form()}</div>
    </header>
    <section class="kpis">{kpis}</section>
    <section class="grid">
      <div class="card"><h2>Outstanding by age</h2><canvas id="aging"></canvas></div>
      <div class="card"><h2>Who we can reach</h2><canvas id="split"></canvas></div>
      <div class="card wide"><h2>Total outstanding — week over week</h2><canvas id="trend"></canvas></div>
    </section>
    <section class="grid">
      <div class="card"><h2>Aging summary</h2>
        <table><thead><tr><th>Bucket</th><th class=n>Clients</th><th class=n>Amount</th></tr></thead>
        <tbody>{aging_rows}</tbody></table></div>
      <div class="card"><h2>Top 15 debtors</h2>
        <table><thead><tr><th>Client</th><th class=n>Outstanding</th><th class=n>Bills</th>
        <th class=n>Days</th><th>Tone</th></tr></thead><tbody>{top_rows}</tbody></table></div>
    </section>
    <section class="card">
      <h2>Manual follow-up — {s['n_manual']} clients (no usable mobile)
        <a class="btn" href="/manual.csv">Download CSV</a></h2>
      <table><thead><tr><th>Client</th><th>Phone</th><th class=n>Outstanding</th><th class=n>Bills</th></tr></thead>
      <tbody>{manual_rows}</tbody></table>
    </section>
    <section class="card">
      <h2>All owing clients ({s['n_owing']})</h2>
      <table id="allt"><thead><tr><th>Client</th><th>Mobile</th><th class=n>Outstanding</th>
      <th class=n>Bills</th><th class=n>Days overdue</th><th>Action</th></tr></thead>
      <tbody>{all_rows}</tbody></table>
    </section>
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
    <script>
      const opts = {{plugins:{{legend:{{display:false}}}},maintainAspectRatio:false}};
      new Chart(aging, {{type:'bar', data:{{labels:{aging_lbl},
        datasets:[{{data:{aging_js}, backgroundColor:'#4f7cff'}}]}}, options:opts}});
      new Chart(split, {{type:'doughnut', data:{{labels:['Auto-callable','Manual','Net-credit'],
        datasets:[{{data:{split_js}, backgroundColor:['#2ecc71','#f1c40f','#bdc3c7']}}]}},
        options:{{maintainAspectRatio:false}}}});
      new Chart(trend, {{type:'line', data:{{labels:{trend_lbl},
        datasets:[{{data:{trend_val}, borderColor:'#4f7cff', tension:.3, fill:false}}]}}, options:opts}});
    </script>
    """


def _page(body):
    return f"""<!doctype html><html><head><meta charset=utf-8>
    <meta name=viewport content="width=device-width,initial-scale=1">
    <title>Aura Dues Dashboard</title><style>
    :root{{--bg:#f4f6fb;--card:#fff;--ink:#1a2233;--mut:#6b7280;--line:#e5e8f0;--brand:#4f7cff}}
    *{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);
      font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:24px}}
    h1{{font-size:20px;margin:0}} h2{{font-size:14px;margin:0 0 12px;color:var(--mut);
      display:flex;justify-content:space-between;align-items:center}}
    header{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:20px}}
    .meta{{color:var(--mut);display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
    .kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:20px}}
    .kpi{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}}
    .kpi .v{{font-size:22px;font-weight:700}} .kpi .l{{color:var(--mut);font-size:12px;margin-top:4px}}
    .kpi .s{{color:var(--mut);font-size:11px}}
    .grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}}
    .card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px}}
    .card.wide{{grid-column:1/-1}} canvas{{height:240px!important}}
    table{{width:100%;border-collapse:collapse;font-size:13px}}
    th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line)}}
    th{{color:var(--mut);font-weight:600}} td.n,th.n{{text-align:right;font-variant-numeric:tabular-nums}}
    .tier{{padding:2px 8px;border-radius:20px;font-size:11px;font-weight:600}}
    .tier.gentle{{background:#e8f8ee;color:#1a8a4a}} .tier.firm{{background:#fef3e0;color:#b5730f}}
    .tier.firmer{{background:#fde8e8;color:#c0392b}}
    .up{{display:inline-flex;gap:8px}} input[type=file]{{font-size:12px}}
    button,.btn{{background:var(--brand);color:#fff;border:0;border-radius:8px;padding:7px 14px;
      font-size:12px;font-weight:600;cursor:pointer;text-decoration:none}}
    .empty{{max-width:520px;margin:80px auto;text-align:center;background:var(--card);
      padding:40px;border-radius:16px;border:1px solid var(--line)}}
    @media(max-width:800px){{.grid{{grid-template-columns:1fr}}}}
    </style></head><body>{body}</body></html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)

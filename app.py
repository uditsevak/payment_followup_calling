"""Aura collections: the dashboard that runs on the owner's Mac.

Run:  python3 app.py     ->  http://127.0.0.1:8080, reachable from this Mac only

All data stays on this Mac (config.DATA_DIR). Calls go out, and their results come back,
through the relay on Render (relay_client.py), which holds the Sarvam key and the top-ups;
the cost of each call is kept here, so the balance is worked out here too.
There is no login: nothing outside this Mac can reach the app, and the local_only guard
blocks websites from reaching it through the browser.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

import config
import db
import orchestrate
import parse
import relay_client
import schedule
import snapshot
import worker

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
log = logging.getLogger("app")

BASE = Path(__file__).parent
# the Mac installer writes VERSION next to the code it unpacks; a checkout is "dev"
APP_VERSION = (BASE / "VERSION").read_text().strip() if (BASE / "VERSION").exists() else "dev"
UPLOADS = config.UPLOADS_DIR
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
COLLECT_BUSY_SECONDS = 5          # how often results are fetched while a call is ringing
COLLECT_IDLE_SECONDS = 30

OUTCOME_LABELS = {
    schedule.PROMISED: "Promised to pay",
    schedule.REACHED_NO_DATE: "Talked, no date",
    schedule.NO_ANSWER: "No answer",
    schedule.DISPUTED: "Disputed",
    schedule.WANTS_HUMAN: "Wants a person",
    schedule.CLAIMS_PAID: "Says already paid",
    schedule.WRONG_NUMBER: "Wrong number",
    schedule.REFUSED: "Refused",
}
STATUS_LABELS = {"queued": "Queued", "skipped": "Skipped", "dialing": "Calling", "completed": "Completed",
                 "no_result": "No result", "failed": "Failed"}
BUCKET_LABELS = {"current": "Not yet due", "1_30": "1–30 days", "31_90": "31–90 days",
                 "91_365": "91–365 days", "365_plus": "Over 1 year"}
# call outcomes are shown as rubber stamps; problems get red ink
STAMP_LABELS = {
    schedule.PROMISED: "Promised",
    schedule.REACHED_NO_DATE: "No date given",
    schedule.NO_ANSWER: "No answer",
    schedule.DISPUTED: "Disputed",
    schedule.WANTS_HUMAN: "Wants a person",
    schedule.CLAIMS_PAID: "Says paid",
    schedule.WRONG_NUMBER: "Wrong number",
    schedule.REFUSED: "Refused",
}
RED_OUTCOMES = {schedule.DISPUTED, schedule.REFUSED, schedule.WRONG_NUMBER}
BATCH_LABELS = {"running": "Calling", "done": "Finished", "cancelled": "Stopped",
                "interrupted": "Interrupted by restart"}
# which reason a non-callable party is grouped under on the queue page
GROUP_ORDER = ("not_yet_due", "below_threshold", "high_value", "no_phone", "landline_only", "do_not_call",
               "disputed", "manual_hold", "snoozed", "in_progress", "promise_pending", "callback_later",
               "recent_attempt", "attempts_exhausted")


def _expire_stale_calls() -> int:
    conn = db.connect()
    try:
        return db.expire_stale_dialing(conn)
    finally:
        conn.close()


async def _sweep_stale_calls() -> None:
    """Calls whose result never came back become "No result" even when no calling round is
    running (after a restart, or a dial.py call), so a party is never stuck "in progress"."""
    while True:
        await asyncio.sleep(60)
        try:
            await run_in_threadpool(_expire_stale_calls)
        except Exception:
            log.exception("stale-call sweep failed")


def collect_results_once() -> int:
    """Store finished calls waiting on the relay, then tell the relay to delete its copies.

    Only calls placed from this Mac are asked for, so another copy of the app can't take them.
    """
    conn = db.connect()
    try:
        waiting = db.awaiting_results(conn)
    finally:
        conn.close()
    items = relay_client.fetch_results(waiting)
    stored = []
    conn = db.connect()
    try:
        for item in items:
            try:
                report = orchestrate.record_webhook(conn, item["payload"], cost=item.get("cost"))
            except Exception:
                log.exception("couldn't store call result %s; will retry", item["id"])
                continue
            stored.append(item["id"])
            if report is None:
                log.warning("result %s is not a call this app placed; discarded", item["id"])
            elif not report["duplicate"]:
                log.info("call result: %s -> %s%s%s", report["party"], report["outcome"],
                         "  ALERT" if report["alert"] else "", "  (test)" if report["test_mode"] else "")
    finally:
        conn.close()
    relay_client.ack(stored)
    return len(stored)


def _calls_ringing() -> bool:
    conn = db.connect()
    try:
        return db.count_dialing(conn) > 0
    finally:
        conn.close()


async def _collect_results() -> None:
    """Results of finished calls wait on the relay, even while this Mac is off, until collected here."""
    warned = False
    while True:
        try:
            if relay_client.configured():
                await run_in_threadpool(collect_results_once)
                warned = False
        except relay_client.RelayError as e:
            if not warned:
                log.warning("can't collect call results right now: %s", e)
                warned = True
        except Exception:
            log.exception("collecting call results failed")
        busy = await run_in_threadpool(_calls_ringing)
        await asyncio.sleep(COLLECT_BUSY_SECONDS if busy else COLLECT_IDLE_SECONDS)


def _backup_if_due() -> None:
    last = db.newest_backup_time()
    if last and datetime.now() - last < timedelta(hours=24):
        return
    conn = db.connect()
    try:
        if conn.execute("SELECT EXISTS(SELECT 1 FROM parties)").fetchone()[0]:
            log.info("daily backup saved: %s", db.backup_now(conn, "daily").name)
    finally:
        conn.close()


async def _daily_backups() -> None:
    while True:
        try:
            await run_in_threadpool(_backup_if_due)
        except Exception:
            log.exception("daily backup failed")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    UPLOADS.mkdir(parents=True, exist_ok=True)
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    conn = db.connect()                                      # applies any pending upgrade, backup first
    try:
        if n := db.interrupt_unfinished(conn):
            log.warning("%d batch(es) left running by a previous run were marked interrupted", n)
        db.expire_stale_dialing(conn)
    finally:
        conn.close()
    tasks = [asyncio.create_task(t()) for t in (_sweep_stale_calls, _collect_results, _daily_backups)]
    if not relay_client.configured():
        log.warning("RELAY_URL / RELAY_TOKEN not set: calls can't be placed or collected")
    if config.TEST_DIAL_NUMBER:
        log.warning("TEST MODE: every call dials %s", config.TEST_DIAL_NUMBER)
    log.info("data folder: %s", config.DATA_DIR)
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Aura collections", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))


# -------------------------------------------------------------- local only
@app.middleware("http")
async def local_only(request: Request, call_next):
    """No login, so two browser tricks are blocked. A website pointing its own domain name at
    127.0.0.1 is refused by the Host check; a website submitting a form to this app in the
    background is refused by the Origin check on anything that changes data."""
    host = (request.headers.get("host") or "").rsplit(":", 1)[0]
    if host not in LOCAL_HOSTS:
        return JSONResponse({"error": "this app only answers on this Mac"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlsplit(origin).hostname not in LOCAL_HOSTS:
            return JSONResponse({"error": "cross-site request refused"}, status_code=403)
    return await call_next(request)


# only carries one-off messages ("Flags saved.") between pages
app.add_middleware(SessionMiddleware, secret_key=secrets.token_hex(32),
                   session_cookie="aura_session", same_site="strict")


# ----------------------------------------------------------------- rendering
def _fmt_dt(value) -> str:
    if not value:
        return "—"
    try:
        return datetime.fromisoformat(str(value)).strftime("%d %b %Y, %H:%M")
    except ValueError:
        return str(value)


def _fmt_date(value) -> str:
    if not value:
        return "—"
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return str(value)


def _reasons_text(value) -> str:
    """Skip reasons are stored comma-joined; show them labelled."""
    parts = value if isinstance(value, list) else str(value or "").split(",")
    return ", ".join(schedule.label(p.strip()) for p in parts if p and p.strip())


def _fmt_inr(value) -> str:
    v = value or 0
    return ("−" if v < 0 else "") + "₹" + parse.inr(abs(v))


def _fmt_phone(value) -> str:
    s = str(value or "")
    if len(s) == 10 and s.isdigit():
        return f"{s[:5]} {s[5:]}"
    if len(s) == 13 and s.startswith("+91"):
        return f"+91 {s[3:8]} {s[8:]}"
    return s or "—"


def _fmt_dshort(value) -> str:
    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError:
        return str(value or "")
    return f"{d.day} {d:%b}"


templates.env.filters.update(
    inr=_fmt_inr,
    money=parse.money,
    num=lambda v: parse.inr(v or 0),
    phone=_fmt_phone,
    dt=_fmt_dt,
    d=_fmt_date,
    dshort=_fmt_dshort,
    reason=schedule.label,
    reasons=_reasons_text,
    outcome=lambda v: OUTCOME_LABELS.get(v, (v or "—").replace("_", " ")),
    status=lambda v: STATUS_LABELS.get(v, v),
    bstatus=lambda v: BATCH_LABELS.get(v, v),
    bucket=lambda v: BUCKET_LABELS.get(v, v),
    pretty=lambda v: json.dumps(v, indent=2, ensure_ascii=False, default=str),
)
templates.env.globals.update(test_number=config.TEST_DIAL_NUMBER, config=config, app_version=APP_VERSION,
                             OUTCOME_LABELS=OUTCOME_LABELS,
                             STAMP_LABELS=STAMP_LABELS, RED_OUTCOMES=RED_OUTCOMES,
                             bucket_of=lambda days: snapshot.bucket_for(days)[0])
# ?v= on static links changes whenever the files do, so browsers never keep a stale stylesheet
templates.env.globals["asset_v"] = str(int(max((BASE / "static" / f).stat().st_mtime
                                             for f in ("style.css", "app.js"))))


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    ctx["flash"] = request.session.pop("flash", None)
    if "balance" not in ctx:                       # the counter in the top bar; None = relay unreachable
        ctx["balance"] = relay_client.balance()
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def back(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def not_found(request: Request, what: str) -> HTMLResponse:
    return render(request, "not_found.html", status_code=404, what=what)


# --------------------------------------------------------------------- queue
@app.get("/", response_class=HTMLResponse)
def queue_page(request: Request):
    conn = db.connect()
    try:
        rows = db.queue(conn)
        excluded = defaultdict(list)
        owes = []
        for r in rows:
            if r["callable"]:
                continue
            if (r["net_outstanding"] or 0) < 0:
                owes.append(r)
                continue
            group = next((g for g in GROUP_ORDER if g in r["reasons"]), r["reasons"][0])
            excluded[group].append(r)
        groups = sorted(excluded.items(), key=lambda kv: GROUP_ORDER.index(kv[0]) if kv[0] in GROUP_ORDER else 99)
        return render(request, "queue.html", active="queue",
                      kpis=db.kpis(conn, rows),
                      callable_rows=[r for r in rows if r["callable"]],
                      groups=groups,
                      owes=sorted(owes, key=lambda r: r["net_outstanding"]),
                      imports=[i for i in db.list_imports(conn) if i["active"]],
                      batches=db.list_batches(conn, 5),
                      aging=[(b, sum(r["collectable_amount"] or 0 for r in rows if r["bucket"] == b))
                             for b in ("1_30", "31_90", "91_365", "365_plus")],
                      hours_open=schedule.within_calling_hours(),
                      usb_reminder=_usb_reminder(conn))
    finally:
        conn.close()


# ------------------------------------------------------------------- batches
def _calling_problem() -> str | None:
    """Why a calling round can't start right now, in words for staff."""
    test_number = orchestrate.e164(config.TEST_DIAL_NUMBER) if config.TEST_DIAL_NUMBER else ""
    if problem := relay_client.problem(test_number):
        return f"Calls can't start: {problem}."
    if not config.TEST_DIAL_NUMBER:
        b = relay_client.balance(max_age=0)
        if b is None:
            info = relay_client.billing()                     # fetched just now
            if info and info.get("problem"):
                return f"Calls can't start: the top-ups setting (TOPUPS) on Render has a mistake: {info['problem']}"
            return "Calls can't start: the balance couldn't be checked."
        if b["balance"] <= 0:
            return "The balance is used up. Ask for a top-up before calling."
    return None


@app.post("/batches/confirm", response_class=HTMLResponse)
def confirm_batch(request: Request, party_ids: list[int] = Form(default=[])):
    conn = db.connect()
    try:
        rows = {r["party_id"]: r for r in db.queue(conn)}
    finally:
        conn.close()
    chosen = sorted((rows[p] for p in dict.fromkeys(party_ids) if p in rows),
                    key=lambda r: -(r["priority_score"] or 0))
    problems = []
    if not chosen:
        problems.append("Select at least one party.")
    if len(chosen) > config.MAX_BATCH_SIZE:
        problems.append(f"At most {config.MAX_BATCH_SIZE} parties per batch; {len(chosen)} selected.")
    blocked = [r for r in chosen if not r["callable"]]
    if blocked:
        problems.append("Some selected parties can no longer be called. Go back and reselect.")
    if not problems and (problem := _calling_problem()):
        problems.append(problem)
    return render(request, "confirm_batch.html", active="queue", chosen=chosen, blocked=blocked,
                  problems=problems, total=sum(r["collectable_amount"] or 0 for r in chosen),
                  cost=len(chosen) * config.EST_MINUTES_PER_CALL * config.COST_PER_MINUTE,
                  outside_hours=not config.TEST_DIAL_NUMBER and not schedule.within_calling_hours())


def _start_batch(request: Request, party_ids: list[int], back_to: str) -> RedirectResponse:
    if problem := _calling_problem():
        flash(request, f"Not started. {problem}", "error")
        return back(back_to)
    conn = db.connect()
    try:
        batch_id = db.create_batch(conn, party_ids, test_number=config.TEST_DIAL_NUMBER)
    except ValueError as e:
        flash(request, f"Not started. {e}", "error")
        return back(back_to)
    finally:
        conn.close()
    worker.start(batch_id, relay_client.RelayProvider())
    return back(f"/batches/{batch_id}")


@app.post("/batches")
def start_batch(request: Request, party_ids: list[int] = Form(default=[])):
    return _start_batch(request, party_ids, "/")


@app.get("/batches/{batch_id}", response_class=HTMLResponse)
def batch_page(request: Request, batch_id: int):
    conn = db.connect()
    try:
        detail = db.batch_detail(conn, batch_id)
    finally:
        conn.close()
    if detail is None:
        return not_found(request, "batch")
    return render(request, "batch.html", active="queue", detail=detail)


@app.get("/batches/{batch_id}/status.json")
def batch_status(batch_id: int):
    conn = db.connect()
    try:
        detail = db.batch_detail(conn, batch_id)
    finally:
        conn.close()
    if detail is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    batch = detail["batch"]
    return {
        "status": batch["status"],
        "finished": batch["status"] != "running" and not detail["counts"].get("dialing"),
        "counts": detail["counts"],
        "attempts": [_attempt_json(a) for a in detail["attempts"]],
    }


def _attempt_json(a: dict) -> dict:
    stamp, info = None, ""
    if a["status"] == "completed":
        stamp = STAMP_LABELS.get(a["outcome"], (a["outcome"] or "").replace("_", " "))
        if a["outcome"] == schedule.PROMISED and a["promise_date"]:
            stamp += f" · {_fmt_dshort(a['promise_date'])}"
    elif a["status"] == "skipped":
        info = _reasons_text(a["skip_reason"])
    elif a["status"] == "failed":
        info = ((a["error"] or "").strip().splitlines() or ["Couldn't start the call"])[0][:160]
    elif a["status"] == "no_result":
        info = "No result came back from Sarvam"
    return {"id": a["id"], "party_id": a["party_id"], "status": a["status"],
            "status_label": STATUS_LABELS.get(a["status"], a["status"]), "stamp": stamp,
            "red": a["outcome"] in RED_OUTCOMES, "info": info,
            "duration": round(a["duration"]) if a["duration"] else None}


@app.post("/batches/{batch_id}/cancel")
def cancel_batch(request: Request, batch_id: int):
    conn = db.connect()
    try:
        db.cancel_batch(conn, batch_id)
    finally:
        conn.close()
    flash(request, "Remaining calls stopped. Calls already ringing will still finish and be recorded.", "info")
    return back(f"/batches/{batch_id}")


# ------------------------------------------------------------------- parties
@app.get("/parties/{party_id}", response_class=HTMLResponse)
def party_page(request: Request, party_id: int):
    conn = db.connect()
    try:
        detail = db.party_detail(conn, party_id)
    finally:
        conn.close()
    if detail is None:
        return not_found(request, "party")
    return render(request, "party.html", active="queue", d=detail,
                  in_flight=any(a["status"] == "dialing" for a in detail["attempts"]),
                  mobiles=[p for p in detail["party"]["phones"] if p["kind"] == "mobile"])


@app.get("/parties/{party_id}/attempts.json")
def party_attempts(party_id: int):
    conn = db.connect()
    try:
        detail = db.party_detail(conn, party_id)
    finally:
        conn.close()
    if detail is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"in_flight": any(a["status"] == "dialing" for a in detail["attempts"]),
            "statuses": {a["id"]: a["status"] for a in detail["attempts"]}}


@app.post("/parties/{party_id}/call")
def call_party(request: Request, party_id: int):
    return _start_batch(request, [party_id], f"/parties/{party_id}")


def _edit_party(request: Request, party_id: int, message: str, **fields) -> RedirectResponse:
    conn = db.connect()
    try:
        if db.get_party(conn, party_id) is None:
            flash(request, "Unknown party.", "error")
            return back("/")
        db.update_party(conn, party_id, **fields)
    finally:
        conn.close()
    flash(request, message, "ok")
    return back(f"/parties/{party_id}")


@app.post("/parties/{party_id}/flags")
def set_flags(request: Request, party_id: int, do_not_call: str | None = Form(None),
              manual_hold: str | None = Form(None), disputed: str | None = Form(None)):
    fields = {"do_not_call": int(bool(do_not_call)), "manual_hold": int(bool(manual_hold)),
              "disputed": int(bool(disputed))}
    if not (fields["manual_hold"] or fields["disputed"]):
        fields["hold_reason"] = None
    return _edit_party(request, party_id, "Flags saved.", **fields)


@app.post("/parties/{party_id}/notes")
def set_notes(request: Request, party_id: int, notes: str = Form("")):
    return _edit_party(request, party_id, "Notes saved.", notes=notes.strip()[:4000])


@app.post("/parties/{party_id}/snooze")
def set_snooze(request: Request, party_id: int, days: int = Form(0)):
    days = max(0, min(days, 90))
    until = (date.today() + timedelta(days=days)).isoformat() if days else None
    return _edit_party(request, party_id, f"Snoozed for {days} days." if days else "Snooze cleared.",
                       snooze_until=until)


@app.post("/parties/{party_id}/phones")
def add_phone(request: Request, party_id: int, number: str = Form("")):
    conn = db.connect()
    try:
        phone = db.add_phone(conn, party_id, number)
    except ValueError as e:
        flash(request, str(e), "error")
        return back(f"/parties/{party_id}")
    finally:
        conn.close()
    note = "" if phone.kind == "mobile" else " It's a landline, so it won't be dialled."
    flash(request, f"Added {phone.number}.{note}", "ok")
    return back(f"/parties/{party_id}")


@app.post("/parties/{party_id}/primary")
def set_primary(request: Request, party_id: int, number: str = Form("")):
    conn = db.connect()
    try:
        party = db.get_party(conn, party_id)
    finally:
        conn.close()
    if party is None or not any(p["number"] == number and p["kind"] == "mobile" for p in party["phones"]):
        flash(request, "Only one of this party's mobile numbers can be the calling number.", "error")
        return back(f"/parties/{party_id}")
    return _edit_party(request, party_id, f"Calls will now go to {number}.", primary_phone=number)


# ------------------------------------------------------------------- imports
@app.get("/imports", response_class=HTMLResponse)
def imports_page(request: Request):
    conn = db.connect()
    try:
        imports = db.list_imports(conn)
    finally:
        conn.close()
    return render(request, "imports.html", active="imports", imports=imports)


@app.post("/imports")
def upload(request: Request, file: UploadFile = File(...)):
    name = Path(file.filename or "").name
    if not name.lower().endswith(".csv"):
        flash(request, "Upload the export as a .csv file (in Numbers or Excel: File → Export → CSV).", "error")
        return back("/imports")
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        flash(request, "That file is larger than 5 MB, which is far bigger than an outstanding report.", "error")
        return back("/imports")
    path = UPLOADS / f"{datetime.now():%Y%m%d_%H%M%S}_{re.sub(r'[^A-Za-z0-9._-]', '_', name)}"
    path.write_bytes(data)
    conn = db.connect()
    try:
        summary = db.import_export(conn, str(path), name)
    except db.ImportRejected as e:
        path.unlink(missing_ok=True)
        flash(request, str(e), "error")
        return back("/imports")
    except Exception:
        log.exception("import of %s failed", name)
        flash(request, "That file couldn't be read as a Softcon outstanding report.", "error")
        return back("/imports")
    finally:
        conn.close()
    warn = f" {len(summary['warnings'])} warning(s) to review." if summary["warnings"] else ""
    flash(request, f"Imported {summary['parties']} parties for {summary['salesperson']}.{warn}",
          "error" if summary["warnings"] else "ok")
    return back(f"/imports/{summary['import_id']}")


@app.get("/imports/{import_id}", response_class=HTMLResponse)
def import_page(request: Request, import_id: int):
    conn = db.connect()
    try:
        imp = db.get_import(conn, import_id)
        if imp is None:
            return not_found(request, "upload")
        stats = db.import_stats(conn, import_id)
        diff = db.import_diff(conn, import_id)
    finally:
        conn.close()
    return render(request, "import_detail.html", active="imports", imp=imp, stats=stats, diff=diff)



# ------------------------------------------------------------ calls + balance
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@app.get("/calls", response_class=HTMLResponse)
def calls_page(request: Request, date_from: str = "", date_to: str = "", q: str = "", outcome: str = "",
               salesperson: str = "", mode: str = "all"):
    f = {"date_from": date_from if _DATE.match(date_from) else "",
         "date_to": date_to if _DATE.match(date_to) else "",
         "q": q.strip()[:80], "outcome": outcome if outcome in OUTCOME_LABELS else "",
         "salesperson": salesperson, "mode": mode if mode in ("all", "real", "test") else "all"}
    conn = db.connect()
    try:
        rows = db.calls(conn, **f)
        people = db.salespersons(conn)
    finally:
        conn.close()
    totals = {
        "calls": len(rows),
        "connected": sum(1 for r in rows if r["outcome"] and r["outcome"] != schedule.NO_ANSWER),
        "promised": sum(1 for r in rows if r["outcome"] == schedule.PROMISED),
        "minutes": sum(db.billed_minutes(r["duration"]) for r in rows),
        "cost": sum(r["cost"] or 0 for r in rows),
        "test_cost": sum(r["cost"] or 0 for r in rows if r["test_mode"]),
        "by_outcome": Counter(r["outcome"] for r in rows if r["outcome"]),
    }
    return render(request, "calls.html", active="calls", rows=rows, f=f, totals=totals, salespersons=people)


@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request):
    info = relay_client.billing(max_age=0)
    conn = db.connect()
    try:
        months = db.spend_by_month(conn)
    finally:
        conn.close()
    # balance() reuses the top-ups just fetched, so the top bar agrees with the page
    return render(request, "billing.html", active="billing", billing=info, balance=relay_client.balance(),
                  months=months)


# ------------------------------------------------------------------- backups
def _usb_reminder(conn) -> dict | None:
    """Backups sit on this Mac's own disk; once a week, ask for a copy on a USB drive."""
    last = db.newest_backup_time()
    if last is None:
        return None
    copied = db.get_setting(conn, "usb_copied_at")
    if copied and datetime.now() - datetime.fromisoformat(copied) < timedelta(days=config.USB_REMINDER_DAYS):
        return None
    return {"last_backup": last.isoformat(timespec="minutes"), "copied": copied}


@app.post("/backups/open")
def open_backups(request: Request):
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(config.BACKUP_DIR)])       # shows the folder in Finder
    else:
        flash(request, f"Backups are in {config.BACKUP_DIR}", "info")
    return back("/")


@app.post("/backups/copied")
def backups_copied(request: Request):
    conn = db.connect()
    try:
        db.set_setting(conn, "usb_copied_at", datetime.now().isoformat(timespec="seconds"))
    finally:
        conn.close()
    flash(request, f"Noted. The next reminder is in {config.USB_REMINDER_DAYS} days.", "ok")
    return back("/")


# ------------------------------------------------------------------- health
@app.get("/health")
def health():
    """Also tells the Mac's updater whether a restart is safe: not while calls are queued or ringing."""
    conn = db.connect()
    try:
        busy = db.count_dialing(conn) > 0 or bool(
            conn.execute("SELECT 1 FROM batches WHERE status='running' LIMIT 1").fetchone())
    finally:
        conn.close()
    return {"ok": True, "version": APP_VERSION, "busy": busy}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8080")))

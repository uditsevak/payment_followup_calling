"""Aura collections dashboard + Sarvam webhook, in one FastAPI app.

Run:     python3 app.py          (http://127.0.0.1:8080, the port ngrok forwards to)
Expose:  ngrok http 8080  ->  SARVAM_WEBHOOK_URL=https://<ngrok-url>/webhook/sarvam

The ngrok URL is public, so everything except /webhook/sarvam and /health requires the
DASHBOARD_PASSWORD login.
"""
from __future__ import annotations
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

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
import schedule
import snapshot
import voice
import worker

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
log = logging.getLogger("app")

BASE = Path(__file__).parent
HOOKS = BASE / "data" / "webhooks"
UPLOADS = BASE / "data" / "uploads"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_WEBHOOK_BYTES = 1024 * 1024
PUBLIC_PREFIXES = ("/login", "/webhook/sarvam", "/health", "/static/")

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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    HOOKS.mkdir(parents=True, exist_ok=True)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    try:
        if n := db.interrupt_unfinished(conn):
            log.warning("%d batch(es) left running by a previous run were marked interrupted", n)
        db.expire_stale_dialing(conn)
    finally:
        conn.close()
    sweeper = asyncio.create_task(_sweep_stale_calls())
    if not os.getenv("DASHBOARD_PASSWORD"):
        log.warning("DASHBOARD_PASSWORD is not set: nobody can log in")
    if config.TEST_DIAL_NUMBER:
        log.warning("TEST MODE: every call dials %s", config.TEST_DIAL_NUMBER)
    yield
    sweeper.cancel()


app = FastAPI(title="Aura collections", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))


# --------------------------------------------------------------------- auth
@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith(PUBLIC_PREFIXES) or request.session.get("user"):
        return await call_next(request)
    if request.method != "GET" or path.endswith(".json"):
        return JSONResponse({"error": "login required"}, status_code=401)
    return RedirectResponse(f"/login?next={quote(path)}", status_code=303)


# added after require_login so it wraps it: the session is loaded before the login check
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SESSION_SECRET") or secrets.token_hex(32),
                   session_cookie="aura_session", max_age=12 * 3600, same_site="lax")


def _safe_next(target: str | None) -> str:
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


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
templates.env.globals.update(test_number=config.TEST_DIAL_NUMBER, config=config, OUTCOME_LABELS=OUTCOME_LABELS,
                             STAMP_LABELS=STAMP_LABELS, RED_OUTCOMES=RED_OUTCOMES,
                             bucket_of=lambda days: snapshot.bucket_for(days)[0])
# ?v= on static links changes whenever the files do, so browsers never keep a stale stylesheet
templates.env.globals["asset_v"] = str(int(max((BASE / "static" / f).stat().st_mtime
                                             for f in ("style.css", "app.js"))))


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    ctx["flash"] = request.session.pop("flash", None)
    if request.session.get("user") and "balance" not in ctx:      # the counter in the top bar
        conn = db.connect()
        try:
            ctx["balance"] = db.balance(conn)
        finally:
            conn.close()
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def back(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def not_found(request: Request, what: str) -> HTMLResponse:
    return render(request, "not_found.html", status_code=404, what=what)


# --------------------------------------------------------------------- login
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", next=_safe_next(next), error=None,
                  configured=bool(os.getenv("DASHBOARD_PASSWORD")))


@app.post("/login")
def login(request: Request, password: str = Form(""), next: str = Form("/")):
    expected = os.getenv("DASHBOARD_PASSWORD", "")
    if expected and hmac.compare_digest(password.encode(), expected.encode()):
        request.session["user"] = "staff"
        return back(_safe_next(next))
    time.sleep(1)                                              # slow down guessing on a public URL
    error = "Wrong password." if expected else "DASHBOARD_PASSWORD is not set in .env."
    return render(request, "login.html", status_code=401, next=_safe_next(next), error=error,
                  configured=bool(expected))


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return back("/login")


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
                      hours_open=schedule.within_calling_hours())
    finally:
        conn.close()


# ------------------------------------------------------------------- batches
def _balance_left() -> float:
    conn = db.connect()
    try:
        return db.balance(conn)["balance"]
    finally:
        conn.close()


def _sarvam_problem() -> str | None:
    try:
        voice.SarvamConfig.from_env()
    except RuntimeError as e:
        return str(e)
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
    if not config.TEST_DIAL_NUMBER and _balance_left() <= 0:
        problems.append("The balance is used up. Add money before calling.")
    if sarvam := _sarvam_problem():
        problems.append(f"Sarvam is not configured: {sarvam}")
    elif not problems and (hook := orchestrate.webhook_problem(os.getenv("SARVAM_WEBHOOK_URL", ""))):
        problems.append(f"Call results can't reach the dashboard: {hook}")
    return render(request, "confirm_batch.html", active="queue", chosen=chosen, blocked=blocked,
                  problems=problems, total=sum(r["collectable_amount"] or 0 for r in chosen),
                  cost=len(chosen) * config.EST_MINUTES_PER_CALL * config.COST_PER_MINUTE,
                  outside_hours=not config.TEST_DIAL_NUMBER and not schedule.within_calling_hours())


def _start_batch(request: Request, party_ids: list[int], back_to: str) -> RedirectResponse:
    try:
        provider = voice.SarvamProvider(voice.SarvamConfig.from_env())
    except RuntimeError as e:
        flash(request, f"Not started. Sarvam is not configured: {e}", "error")
        return back(back_to)
    if problem := orchestrate.webhook_problem(os.getenv("SARVAM_WEBHOOK_URL", "")):
        flash(request, f"Not started. Call results can't reach the dashboard: {problem}", "error")
        return back(back_to)
    if not config.TEST_DIAL_NUMBER and _balance_left() <= 0:
        flash(request, "Not started. The balance is used up; add money before calling.", "error")
        return back(back_to)
    conn = db.connect()
    try:
        batch_id = db.create_batch(conn, party_ids, test_number=config.TEST_DIAL_NUMBER)
    except ValueError as e:
        flash(request, f"Not started. {e}", "error")
        return back(back_to)
    finally:
        conn.close()
    worker.start(batch_id, provider)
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
    conn = db.connect()
    try:
        topups, months = db.list_topups(conn), db.spending_by_month(conn)
    finally:
        conn.close()
    return render(request, "billing.html", active="billing", topups=topups, months=months)


# ------------------------------------------------------------------- webhook
@app.post("/webhook/sarvam")
async def sarvam_webhook(request: Request):
    if int(request.headers.get("content-length") or 0) > MAX_WEBHOOK_BYTES:
        return JSONResponse({"ok": False, "error": "payload too large"}, status_code=413)
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "expected a JSON object"}, status_code=400)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    (HOOKS / f"{stamp}.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    def record():
        conn = db.connect()
        try:
            return orchestrate.record_webhook(conn, payload)
        finally:
            conn.close()

    report = await run_in_threadpool(record)
    if report is None:
        log.warning("webhook %s did not match any call we placed (attempt_id=%r)", stamp, payload.get("attempt_id"))
        return {"ok": True, "matched": False}
    log.info("webhook: %s -> %s%s%s%s", report["party"], report["outcome"],
             "  ALERT" if report["alert"] else "", "  (test)" if report["test_mode"] else "",
             "  (duplicate ignored)" if report["duplicate"] else "")
    return {"ok": True, "matched": True, "duplicate": report["duplicate"], "outcome": report["outcome"]}


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/webhooks/latest")
def latest_webhook():
    files = sorted(HOOKS.glob("*.json"))
    return json.loads(files[-1].read_text()) if files else {"error": "none captured yet"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8080")))

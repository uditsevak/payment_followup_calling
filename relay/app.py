"""The relay: the only part of the system on the internet. Runs on Render.

It exists so the owner's Mac never holds the Sarvam key or the balance:
  - places calls for the Mac app (POST /v1/calls), with the Sarvam key it alone holds
  - receives Sarvam's end-of-call webhooks at a fixed URL with a secret in the path
  - keeps each result in an inbox until the Mac collects it, then deletes it
  - keeps the billing ledger: top-ups (added by you on /admin) and the cost of each call
  - refuses real calls when the balance is used up or outside calling hours (IST)
  - serves the Mac app's code (GET /v1/app/bundle) and its one-time installer (GET /install.sh).
    Render deploys only commits that passed checks.py, so the Mac only ever updates to those.

What it stores: call ids, lengths and costs, top-ups, and results only until the Mac
collects them (or INBOX_RETENTION_DAYS). No party names, phone numbers or amounts are kept.

Run locally:  uvicorn relay.app:app --port 8090      (from the repo root)
On Render:    see render.yaml
"""
from __future__ import annotations
import base64
import functools
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))                                       # shared voice.py at the repo root
import voice  # noqa: E402

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s relay: %(message)s")
log = logging.getLogger("relay")

IST = timezone(timedelta(hours=5, minutes=30))   # India has no daylight saving: a fixed offset is exact


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _e164(raw: str) -> str:
    """'98765 43210', '919876543210' and '+91 98765-43210' all become '+919876543210'."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    return "+" + digits if digits else ""


DB_PATH = _env("RELAY_DB_PATH", "relay.db")
CLIENT_TOKEN = _env("CLIENT_TOKEN")              # the Mac app's key
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")          # yours, for /admin
WEBHOOK_SECRET = _env("WEBHOOK_SECRET")          # in the webhook URL given to Sarvam
PUBLIC_URL = (_env("PUBLIC_URL") or _env("RENDER_EXTERNAL_URL")).rstrip("/")
TEST_NUMBERS = {_e164(n) for n in _env("TEST_NUMBERS").split(",") if n.strip()}
COST_PER_MINUTE = float(_env("COST_PER_MINUTE", "4.5"))
CALL_START_HOUR = int(_env("CALL_START_HOUR", "9"))
CALL_END_HOUR = int(_env("CALL_END_HOUR", "21"))
INBOX_RETENTION_DAYS = int(_env("INBOX_RETENTION_DAYS", "30"))
MAX_BODY = 1024 * 1024
_E164_IN = re.compile(r"^\+91[6-9]\d{9}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    call_ref TEXT UNIQUE NOT NULL,     -- the Mac's id for the call, echoed back by Sarvam
    attempt_id TEXT UNIQUE,            -- Sarvam's id
    test_mode INTEGER NOT NULL,
    status TEXT NOT NULL,              -- starting | dialing | completed | failed
    duration REAL,
    cost REAL,                         -- charged to the balance unless test_mode
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    call_id INTEGER NOT NULL REFERENCES calls(id),
    payload TEXT NOT NULL,             -- Sarvam's webhook, held until the Mac collects it
    cost REAL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS topups (
    id INTEGER PRIMARY KEY,
    amount REAL NOT NULL,              -- negative corrects a mistake
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


# ------------------------------------------------------------------ storage
def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn


def now_ist() -> datetime:
    return datetime.now(IST)


def _ts(dt: datetime | None = None) -> str:
    return (dt or now_ist()).isoformat(timespec="seconds")


def call_cost(duration: float | None) -> float:
    """Charged per STARTED minute, like Sarvam bills: 67 seconds = 2 minutes. No talk time, no charge."""
    minutes = math.ceil(duration / 60) if duration and duration > 0 else 0
    return round(minutes * COST_PER_MINUTE, 2)


def balance(conn) -> dict:
    added = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM topups").fetchone()[0]
    spent, test_spent = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN test_mode=0 THEN cost END), 0),"
        " COALESCE(SUM(CASE WHEN test_mode=1 THEN cost END), 0) FROM calls").fetchone()
    return {"balance": round(added - spent, 2), "added": round(added, 2), "spent": round(spent, 2),
            "test_spent": round(test_spent, 2), "cost_per_minute": COST_PER_MINUTE}


def within_calling_hours(at: datetime | None = None) -> bool:
    at = (at or now_ist()).astimezone(IST)
    return CALL_START_HOUR <= at.hour < CALL_END_HOUR


# --------------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(_app: FastAPI):
    connect().close()
    missing = [k for k, v in {"CLIENT_TOKEN": CLIENT_TOKEN, "ADMIN_PASSWORD": ADMIN_PASSWORD,
                              "WEBHOOK_SECRET": WEBHOOK_SECRET, "PUBLIC_URL/RENDER_EXTERNAL_URL": PUBLIC_URL}.items()
               if not v]
    if missing:
        log.warning("not configured: %s", ", ".join(missing))
    yield


app = FastAPI(title="Aura relay", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _client_ok(request: Request) -> bool:
    supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    return bool(CLIENT_TOKEN) and hmac.compare_digest(supplied.encode(), CLIENT_TOKEN.encode())


def _denied() -> JSONResponse:
    return JSONResponse({"error": "unauthorised"}, status_code=401)


def _webhook_url() -> str:
    return f"{PUBLIC_URL}/webhook/sarvam/{WEBHOOK_SECRET}"


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/ping")
def ping(request: Request, test_number: str = ""):
    """The Mac checks this before starting calls."""
    if not _client_ok(request):
        return _denied()
    try:
        voice.SarvamConfig.from_env()
        sarvam = None
    except RuntimeError as e:
        sarvam = str(e)
    return {"ok": True, "sarvam_problem": sarvam,
            "webhook_ready": bool(PUBLIC_URL and WEBHOOK_SECRET),
            "test_number_allowed": (_e164(test_number) in TEST_NUMBERS) if test_number else None,
            "within_calling_hours": within_calling_hours()}


@app.post("/v1/calls")
def start_call(request: Request, body: dict):
    if not _client_ok(request):
        return _denied()
    to_number = str(body.get("to_number") or "")
    variables = body.get("variables")
    metadata = body.get("metadata") or {}
    test_mode = bool(body.get("test_mode"))
    call_ref = str(metadata.get("call_ref") or "") if isinstance(metadata, dict) else ""
    if not (_E164_IN.match(to_number) and isinstance(variables, dict) and call_ref
            and all(isinstance(v, str) for v in variables.values())):
        return JSONResponse({"error": "bad request: to_number, variables and metadata.call_ref are required"},
                            status_code=400)
    if not (PUBLIC_URL and WEBHOOK_SECRET):
        return JSONResponse({"error": "the relay's webhook URL is not configured"}, status_code=503)

    conn = connect()
    try:
        if test_mode:
            # test calls are free, so they may only ring numbers you registered as yours
            if to_number not in TEST_NUMBERS:
                return JSONResponse({"error": f"{to_number} is not a registered test number"}, status_code=403)
        else:
            if not within_calling_hours():
                return JSONResponse({"error": "outside calling hours"}, status_code=409)
            if balance(conn)["balance"] <= 0:
                return JSONResponse({"error": "balance_used_up"}, status_code=402)
        try:
            with conn:
                row_id = conn.execute(
                    "INSERT INTO calls(call_ref, test_mode, status, created_at) VALUES (?,?, 'starting', ?)",
                    (call_ref, int(test_mode), _ts())).lastrowid
        except sqlite3.IntegrityError:
            return JSONResponse({"error": "this call_ref was already used"}, status_code=409)

        try:
            provider = voice.SarvamProvider(voice.SarvamConfig.from_env())
            attempt_id = provider.start_call(voice.CallRequest(
                to_number=to_number, variables=variables, webhook_url=_webhook_url(),
                metadata=metadata, test_mode=test_mode))
        except Exception as e:                       # Sarvam refused, or not configured
            with conn:
                conn.execute("UPDATE calls SET status='failed', completed_at=? WHERE id=?", (_ts(), row_id))
            log.warning("call %s not started: %s", call_ref, e)
            return JSONResponse({"error": str(e)[:1500]}, status_code=502)
        with conn:
            conn.execute("UPDATE calls SET attempt_id=?, status='dialing' WHERE id=? AND status='starting'",
                         (attempt_id, row_id))
        log.info("call %s started%s", call_ref, " (test)" if test_mode else "")
        return {"attempt_id": attempt_id}
    finally:
        conn.close()


@app.post("/webhook/sarvam/{secret}")
async def sarvam_webhook(secret: str, request: Request):
    if not (WEBHOOK_SECRET and hmac.compare_digest(secret.encode(), WEBHOOK_SECRET.encode())):
        return JSONResponse({"error": "not found"}, status_code=404)
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)

    attempt_id = str(payload.get("attempt_id") or "")
    meta = (payload.get("webhook_config") or {}).get("metadata") or {}
    call_ref = str(meta.get("call_ref") or "") if isinstance(meta, dict) else ""
    conn = connect()
    try:
        row = None
        if attempt_id:
            row = conn.execute("SELECT * FROM calls WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None and call_ref:
            row = conn.execute("SELECT * FROM calls WHERE call_ref=?", (call_ref,)).fetchone()
        if row is None:
            log.warning("webhook for an unknown call (attempt_id=%r)", attempt_id)
            return {"ok": True, "matched": False}
        if row["status"] == "completed":
            return {"ok": True, "matched": True, "duplicate": True}     # Sarvam retried: never charge twice
        duration = float(payload.get("duration") or 0)
        cost = call_cost(duration)
        with conn:
            done = conn.execute(
                "UPDATE calls SET status='completed', duration=?, cost=?, completed_at=?,"
                " attempt_id=COALESCE(attempt_id, ?) WHERE id=? AND status<>'completed'",
                (duration, cost, _ts(), attempt_id or None, row["id"])).rowcount
            if done:
                conn.execute("INSERT INTO inbox(call_id, payload, cost, received_at) VALUES (?,?,?,?)",
                             (row["id"], json.dumps(payload, ensure_ascii=False), cost, _ts()))
            conn.execute("DELETE FROM inbox WHERE received_at < ?",
                         (_ts(now_ist() - timedelta(days=INBOX_RETENTION_DAYS)),))
        return {"ok": True, "matched": True, "duplicate": not done}
    finally:
        conn.close()


@app.get("/v1/results")
def results(request: Request, limit: int = 50, refs: str = ""):
    """Finished calls waiting for the Mac, oldest first.

    refs (comma-separated call_refs) limits this to calls the asking Mac placed itself, so a
    second copy of the app (e.g. a developer's) never takes the owner's results.
    """
    if not _client_ok(request):
        return _denied()
    wanted = [r for r in refs.split(",") if r][:500]
    conn = connect()
    try:
        if refs:
            rows = conn.execute(
                f"SELECT i.id, i.payload, i.cost FROM inbox i JOIN calls c ON c.id = i.call_id"
                f" WHERE c.call_ref IN ({','.join('?' * len(wanted))}) ORDER BY i.id LIMIT ?",
                (*wanted, max(1, min(limit, 200)))).fetchall() if wanted else []
        else:
            rows = conn.execute("SELECT id, payload, cost FROM inbox ORDER BY id LIMIT ?",
                                (max(1, min(limit, 200)),)).fetchall()
        return {"results": [{"id": r["id"], "payload": json.loads(r["payload"]), "cost": r["cost"]} for r in rows]}
    finally:
        conn.close()


@app.post("/v1/results/ack")
def ack(request: Request, body: dict):
    """The Mac has stored these results: delete them here."""
    if not _client_ok(request):
        return _denied()
    ids = [int(i) for i in body.get("ids") or [] if str(i).isdigit()]
    conn = connect()
    try:
        with conn:
            deleted = conn.executemany("DELETE FROM inbox WHERE id=?", [(i,) for i in ids]).rowcount
        return {"ok": True, "deleted": deleted}
    finally:
        conn.close()


@app.get("/v1/balance")
def get_balance(request: Request):
    if not _client_ok(request):
        return _denied()
    conn = connect()
    try:
        return balance(conn)
    finally:
        conn.close()


def _months(conn) -> list[dict]:
    months: dict[str, dict] = {}
    for r in conn.execute("SELECT created_at, duration, cost FROM calls WHERE test_mode=0 AND status='completed'"
                          " ORDER BY created_at DESC"):
        key = r["created_at"][:7]
        m = months.setdefault(key, {"label": datetime.strptime(key, "%Y-%m").strftime("%b %Y"),
                                    "calls": 0, "minutes": 0, "cost": 0.0})
        m["calls"] += 1
        m["minutes"] += math.ceil(r["duration"] / 60) if r["duration"] else 0
        m["cost"] = round(m["cost"] + (r["cost"] or 0), 2)
    return list(months.values())


@app.get("/v1/billing")
def billing(request: Request):
    if not _client_ok(request):
        return _denied()
    conn = connect()
    try:
        topups = [dict(r) for r in conn.execute("SELECT amount, note, created_at FROM topups ORDER BY id DESC LIMIT 50")]
        return {**balance(conn), "topups": topups, "months": _months(conn)}
    finally:
        conn.close()


# ------------------------------------------------------- Mac app updates
_NOT_SHIPPED = {"checks.py", "check_parser.py"}          # development-only files at the repo root


def _bundle_files() -> list[Path]:
    """The Mac app: top-level modules, pages, styles, requirements, and its launcher/uninstaller."""
    files = [p for p in REPO.glob("*.py") if p.name not in _NOT_SHIPPED]
    files += [p for d in ("templates", "static") for p in (REPO / d).rglob("*")
              if p.is_file() and not p.name.startswith(".")]
    files += [REPO / "requirements.txt", REPO / "mac" / "launcher.py", REPO / "mac" / "uninstall.sh"]
    return sorted(set(files))


@functools.lru_cache(maxsize=1)
def build_bundle() -> tuple[bytes, str]:
    """A byte-for-byte reproducible zip (fixed timestamps, sorted), so its SHA-256 is the version."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in _bundle_files():
            info = zipfile.ZipInfo(path.relative_to(REPO).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if path.suffix == ".sh" else 0o644) << 16
            z.writestr(info, path.read_bytes())
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


@app.get("/v1/app/version")
def app_version(request: Request):
    if not _client_ok(request):
        return _denied()
    data, sha = build_bundle()
    return {"version": sha[:16], "sha256": sha, "size": len(data)}


@app.get("/v1/app/bundle")
def app_bundle(request: Request):
    if not _client_ok(request):
        return _denied()
    data, sha = build_bundle()
    return Response(data, media_type="application/zip", headers={"X-Bundle-SHA256": sha})


@app.get("/install.sh")
def install_script():
    """Public on purpose: the script holds no secrets; it asks for the token when run."""
    text = (REPO / "mac" / "install.sh").read_text().replace("__RELAY_URL__", PUBLIC_URL)
    return Response(text, media_type="text/x-shellscript")


# -------------------------------------------------------------------- admin
def _admin_ok(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    if not (ADMIN_PASSWORD and auth.startswith("Basic ")):
        return False
    try:
        _, _, password = base64.b64decode(auth[6:]).decode().partition(":")
    except ValueError:
        return False
    return hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())


def _ask_login() -> HTMLResponse:
    return HTMLResponse("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="Aura relay"'})


def _same_origin(request: Request) -> bool:
    """Basic-auth credentials ride along on cross-site form posts, so check where a POST came from."""
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    own = f"{request.url.scheme}://{request.url.netloc}"
    return not origin or origin == own or origin.startswith(own + "/") or (PUBLIC_URL and origin.startswith(PUBLIC_URL))


def _money(v: float) -> str:
    v = round(v or 0, 2)
    whole, paise = divmod(round(abs(v) * 100), 100)
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:]); head = head[:-2]
        s = ",".join([head] + parts) + "," + tail
    return ("−" if v < 0 else "") + "₹" + s + (f".{paise:02d}" if paise else "")


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, msg: str = ""):
    if not _admin_ok(request):
        return _ask_login()
    conn = connect()
    try:
        b = balance(conn)
        topups = conn.execute("SELECT * FROM topups ORDER BY id DESC LIMIT 20").fetchall()
        calls = conn.execute("SELECT * FROM calls ORDER BY id DESC LIMIT 30").fetchall()
        waiting = conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
    finally:
        conn.close()
    e = html.escape
    rows_t = "".join(f"<tr><td>{e(t['created_at'][:16].replace('T', ' '))}</td><td class=n>{_money(t['amount'])}</td>"
                     f"<td>{e(t['note'])}</td></tr>" for t in topups) or "<tr><td colspan=3>None yet</td></tr>"
    rows_c = "".join(f"<tr><td>{e(c['created_at'][:16].replace('T', ' '))}</td><td>{e(c['status'])}"
                     f"{' (test)' if c['test_mode'] else ''}</td><td class=n>{round(c['duration'] or 0)}s</td>"
                     f"<td class=n>{_money(c['cost'] or 0)}</td></tr>" for c in calls) or "<tr><td colspan=4>None yet</td></tr>"
    notice = f"<p class=msg>{e(msg)}</p>" if msg else ""
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Aura relay admin</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#1c2530}}
h1{{font-size:1.5rem}} .fig{{font-size:2rem;font-weight:700}} table{{width:100%;border-collapse:collapse;margin:.5rem 0 2rem}}
td,th{{text-align:left;padding:.35rem .5rem;border-bottom:1px solid #e1e6ec}} .n{{text-align:right;font-variant-numeric:tabular-nums}}
form{{display:flex;gap:.5rem;flex-wrap:wrap;margin:1rem 0 2rem}} input{{padding:.45rem;font:inherit}}
button{{padding:.45rem 1rem;font:inherit;font-weight:600;background:#5a3e9e;color:#fff;border:0;border-radius:6px}}
.msg{{background:#e5f2ea;padding:.5rem .75rem;border-radius:6px}} .muted{{color:#7a8594}}</style>
<h1>Aura relay</h1>{notice}
<div class=fig>{_money(b['balance'])}</div>
<p class=muted>Balance · added {_money(b['added'])} · spent {_money(b['spent'])} · test calls (not charged)
{_money(b['test_spent'])} · {waiting} result(s) waiting for the Mac · {_money(COST_PER_MINUTE)}/started minute</p>
<h2>Add money</h2>
<form method=post action=/admin/topups>
<input name=amount inputmode=decimal placeholder="Amount in ₹" required>
<input name=note placeholder="Note, e.g. UPI ref" size=30>
<button>Add</button></form>
<h2>Top-ups</h2><table><tr><th>When</th><th class=n>Amount</th><th>Note</th></tr>{rows_t}</table>
<h2>Recent calls</h2><table><tr><th>When</th><th>Status</th><th class=n>Length</th><th class=n>Cost</th></tr>{rows_c}</table>"""


@app.post("/admin/topups")
def add_topup(request: Request, amount: str = Form(""), note: str = Form("")):
    if not _admin_ok(request):
        return _ask_login()
    if not _same_origin(request):
        return JSONResponse({"error": "cross-site request refused"}, status_code=403)
    try:
        value = round(float(amount.replace(",", "").replace("₹", "")), 2)
    except ValueError:
        return RedirectResponse("/admin?msg=" + quote("Not an amount"), status_code=303)
    if value == 0 or abs(value) > 10_00_000:
        return RedirectResponse("/admin?msg=" + quote("The amount must be non-zero and under 10 lakh"),
                                status_code=303)
    conn = connect()
    try:
        with conn:
            conn.execute("INSERT INTO topups(amount, note, created_at) VALUES (?,?,?)",
                         (value, note.strip()[:200], _ts()))
    finally:
        conn.close()
    log.info("top-up %s (%s)", value, note.strip()[:200])
    return RedirectResponse("/admin?msg=" + quote(f"{'Added' if value > 0 else 'Removed'} {_money(abs(value))}"),
                            status_code=303)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(_env("PORT", "8090")))

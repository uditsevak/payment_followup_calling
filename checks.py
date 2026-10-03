"""Everything that must pass before a change ships.

GitHub runs this on every push; the relay deploys, and the Mac app is offered the update,
only if it passes. Run it yourself before pushing:

    python3 checks.py

Uses a synthetic export (tests/fixture_outstanding.csv) with made-up parties, so it is safe
in git. The end-to-end part runs a fake Sarvam, the real relay and the real Mac app on this
machine; nothing is dialled and nothing leaves the machine.
"""
from __future__ import annotations
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "tests" / "fixture_outstanding.csv"
WORK = Path(tempfile.mkdtemp(prefix="aura-checks-"))

# Isolate everything from any real .env / database on this machine, before importing the app.
os.environ.update({"AURA_DATA_DIR": str(WORK / "unit"), "DB_PATH": str(WORK / "unit" / "aura.db"),
                   "TEST_DIAL_NUMBER": "", "RELAY_URL": "", "RELAY_TOKEN": "", "COST_PER_MINUTE": "4.5",
                   "CALL_START_HOUR": "9", "CALL_END_HOUR": "21"})
(WORK / "unit").mkdir(parents=True)
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import db  # noqa: E402
import parse  # noqa: E402
import snapshot  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("ok    " if ok else "FAIL  ") + name + (f"   ({detail})" if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


# ======================================================================== 1. self-checks
def self_checks() -> None:
    print("\n-- module self-checks")
    for module in ("spoken.py", "history.py", "extract.py"):
        r = subprocess.run([sys.executable, "-B", module], cwd=ROOT, capture_output=True, text=True)
        check(module, r.returncode == 0, (r.stderr or r.stdout).strip()[-300:])
    for script in ("mac/install.sh", "mac/uninstall.sh"):
        r = subprocess.run(["bash", "-n", script], cwd=ROOT, capture_output=True, text=True)
        check(f"{script} syntax", r.returncode == 0, r.stderr.strip()[-300:])


# ======================================================================== 2. data rules
def data_rules() -> None:
    print("\n-- parser and snapshot (PARSER_NOTES rules)")
    r = parse.parse(str(FIXTURE))
    docs = [d for p in r.parties for d in p.documents]
    snaps = snapshot.build_all(r)
    by = {k: v for k, v in snaps.items()}
    check("9 parties, 12 documents, no warnings", (len(r.parties), len(docs), r.warnings) == (9, 12, []))
    check("export date derived from bill date + Due", r.export_date == date(2026, 9, 30), str(r.export_date))
    check("totals: net 2,81,500 / overdue 2,72,500",
          (sum(d.outst for d in docs), sum(d.outst for d in docs if d.outst > 0 and d.is_overdue)) == (281500, 272500))
    check("blank Due means within term (3 lines)", sum(d.days_due is None for d in docs) == 3)
    check("collectable = min(overdue, net): a return nets it down", by["BETA FASHIONS"].collectable_amount == 25000)
    check("buckets by days overdue",
          {k: v.bucket for k, v in by.items() if k in ("ALPHA TEXTILES", "BETA FASHIONS", "ETA EMPORIUM", "IOTA KIDS")}
          == {"ALPHA TEXTILES": "31_90", "BETA FASHIONS": "365_plus", "ETA EMPORIUM": "91_365", "IOTA KIDS": "1_30"})
    expected = {"GAMMA BOUTIQUE": ["no_phone"], "DELTA STORES": ["landline_only"], "EPSILON WEAR": ["not_yet_due"],
                "ZETA COLLECTION": ["below_threshold"], "ETA EMPORIUM": ["high_value"], "THETA TRENDS": ["owes_customer"]}
    check("one exclusion per rule", all(by[k].exclusion_reasons == v for k, v in expected.items()))
    check("3 callable: ALPHA, BETA, IOTA", sorted(k for k, v in by.items() if v.callable)
          == ["ALPHA TEXTILES", "BETA FASHIONS", "IOTA KIDS"])
    beta = next(p for p in r.parties if p.name_key == "BETA FASHIONS")
    check("mobile chosen over landline", beta.primary_phone == "9000000002" and len(beta.phones) == 2)


# ======================================================================== 3. database
def database() -> None:
    print("\n-- database: re-imports, promises, upgrades, backups")
    conn = db.connect()
    s1 = db.import_export(conn, str(FIXTURE), "week1.csv")
    rows = {r["display_name"]: r for r in db.queue(conn)}
    alpha, beta, iota = rows["ALPHA TEXTILES"], rows["BETA FASHIONS"], rows["IOTA KIDS"]
    db.update_party(conn, beta["party_id"], do_not_call=1, notes="call after 4pm")
    db.add_phone(conn, rows["DELTA STORES"]["party_id"], "+91 90000 00044")
    db.create_promise(conn, alpha["party_id"], None, date(2026, 10, 10), 45000, False)
    db.create_promise(conn, iota["party_id"], None, date(2026, 9, 15), 8000, False)     # before the next export
    db.create_promise(conn, beta["party_id"], None, date(2026, 12, 1), 25000, False)

    # week 2: ALPHA paid in full and dropped out of the export; everyone else unchanged
    lines = FIXTURE.read_text().splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if "ALPHA TEXTILES" in l)
    end = next(i for i, l in enumerate(lines) if i > start and l.startswith('"Party Name'))
    week2 = WORK / "week2.csv"
    week2.write_text("".join(lines[:start] + lines[end:]))
    s2 = db.import_export(conn, str(week2), "week2.csv")
    status = {r["party_id"]: r["status"] for r in conn.execute("SELECT party_id, status FROM promises")}
    rows2 = {r["display_name"]: r for r in db.queue(conn)}
    check("first import has no diff; 9 parties", s1["diff"] is None and s1["parties"] == 9)
    check("re-import: no duplicate parties", conn.execute("SELECT COUNT(*) FROM parties").fetchone()[0] == 9)
    check("re-import: staff flag + notes survive", rows2["BETA FASHIONS"]["do_not_call"] == 1
          and rows2["BETA FASHIONS"]["notes"] == "call after 4pm")
    check("re-import: staff-added mobile survives and makes the party callable",
          "landline_only" not in rows2["DELTA STORES"]["reasons"])
    check("promise: party gone from export -> kept", status[alpha["party_id"]] == "kept")
    check("promise: date passed, still owes -> broken", status[iota["party_id"]] == "broken")
    check("promise: date not reached -> open", status[beta["party_id"]] == "open")
    check("diff: ALPHA cleared, Rs 55,000 less outstanding",
          [x["name"] for x in s2["diff"]["cleared"]] == ["ALPHA TEXTILES"] and s2["diff"]["total_collected"] == 55000)

    # an old database (before per-call cost existed) upgrades itself after a backup
    old = WORK / "unit" / "old.db"
    c = db.connect(str(old))
    db.import_export(c, str(FIXTURE), "old.csv")
    pid = c.execute("SELECT id FROM parties LIMIT 1").fetchone()[0]
    with c:
        c.execute("INSERT INTO call_attempts(party_id, status, duration, created_at, dialed_at)"
                  " VALUES (?, 'completed', 67, '2026-09-01T10:00:00', '2026-09-01T10:00:00')", (pid,))
        c.execute("ALTER TABLE call_attempts DROP COLUMN cost")
        c.execute("PRAGMA user_version = 0")
    c.close()
    before = set(config.BACKUP_DIR.glob("*.db")) if config.BACKUP_DIR.exists() else set()
    c = db.connect(str(old))
    made = set(config.BACKUP_DIR.glob("*.db")) - before
    check("upgrade: version bumped, cost added and priced (67s = Rs 9)",
          c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
          and c.execute("SELECT cost FROM call_attempts").fetchone()[0] == 9.0)
    check("upgrade: backup of the old database taken first", any("before-upgrade-v1" in f.name for f in made))
    backup = sqlite3.connect(next(f for f in made if "before-upgrade" in f.name))
    check("upgrade: the backup is the database as it was",
          "cost" not in {r[1] for r in backup.execute("PRAGMA table_info(call_attempts)")})
    backup.close()
    c.close()
    path = db.backup_now(conn, "daily")
    check("daily backup is a complete, readable copy",
          sqlite3.connect(path).execute("SELECT COUNT(*) FROM parties").fetchone()[0] == 9)
    conn.close()


# ======================================================================== 4. end to end
class FakeSarvam(BaseHTTPRequestHandler):
    """Answers like Sarvam's outbound API and remembers what it was asked."""
    calls: list[dict] = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeSarvam.calls.append({"body": body, "key": self.headers.get("X-API-Key")})
        out = json.dumps({"attempt_id": f"fake-{len(FakeSarvam.calls)}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(fn, timeout=30.0, every=0.3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if value := fn():
                return value
        except Exception:
            pass
        time.sleep(every)
    return None


def end_to_end() -> None:
    import requests
    print("\n-- end to end: fake Sarvam -> relay -> Mac app (all on this machine)")
    sarvam_port, relay_port, app_port = _port(), _port(), _port()
    sarvam = ThreadingHTTPServer(("127.0.0.1", sarvam_port), FakeSarvam)
    threading.Thread(target=sarvam.serve_forever, daemon=True).start()
    relay = f"http://127.0.0.1:{relay_port}"
    app = f"http://127.0.0.1:{app_port}"
    common = {"PYTHONPATH": str(ROOT), "PATH": os.environ.get("PATH", ""), "CALL_START_HOUR": "0",
              "CALL_END_HOUR": "24", "COST_PER_MINUTE": "4.5", "PYTHONUNBUFFERED": "1"}
    relay_env = {**common, "RELAY_DB_PATH": str(WORK / "relay.db"), "CLIENT_TOKEN": "client-token",
                 "ADMIN_PASSWORD": "admin-pass", "WEBHOOK_SECRET": "hook-secret", "PUBLIC_URL": relay,
                 "TEST_NUMBERS": "+919999999999", "SARVAM_BASE_URL": f"http://127.0.0.1:{sarvam_port}",
                 "SARVAM_API_KEY": "fake-key", "SARVAM_ORG_ID": "o", "SARVAM_WORKSPACE_ID": "w",
                 "SARVAM_APP_ID": "agent", "SARVAM_APP_VERSION": "1", "SARVAM_CONNECTION_ID": "c",
                 "SARVAM_AGENT_PHONE": "+910000000000"}
    app_env = {**common, "AURA_DATA_DIR": str(WORK / "mac"), "RELAY_URL": relay, "RELAY_TOKEN": "client-token",
               "TEST_DIAL_NUMBER": "", "PORT": str(app_port)}
    (WORK / "mac").mkdir()
    logs = {name: open(WORK / f"{name}.log", "w") for name in ("relay", "app")}
    procs = [
        subprocess.Popen([sys.executable, "-B", "-m", "uvicorn", "relay.app:app", "--port", str(relay_port)],
                         cwd=WORK, env=relay_env, stdout=logs["relay"], stderr=subprocess.STDOUT),
        subprocess.Popen([sys.executable, "-B", str(ROOT / "app.py")], cwd=WORK, env=app_env,
                         stdout=logs["app"], stderr=subprocess.STDOUT),
    ]
    try:
        up = _wait(lambda: requests.get(relay + "/health").ok and requests.get(app + "/health").ok)
        check("relay and Mac app start", bool(up))
        if not up:
            return
        mac = requests.Session()
        mac.headers["Origin"] = app                      # what the browser sends from the dashboard
        admin = {"Authorization": "Basic " + base64.b64encode(b"admin:admin-pass").decode()}
        client = {"Authorization": "Bearer client-token"}

        # --- the update channel and the installer
        check("relay: app update needs the token", requests.get(relay + "/v1/app/version").status_code == 401)
        info = requests.get(relay + "/v1/app/version", headers=client).json()
        bundle = requests.get(relay + "/v1/app/bundle", headers=client)
        check("relay: bundle matches its advertised checksum",
              hashlib.sha256(bundle.content).hexdigest() == info["sha256"] == bundle.headers.get("X-Bundle-SHA256")
              and info["version"] == info["sha256"][:16])
        script = requests.get(relay + "/install.sh").text
        check("relay: install.sh is served with the relay's own address",
              f'RELAY_URL="${{RELAY_URL:-{relay}}}"' in script and "__RELAY_URL__" not in script)
        h = requests.get(app + "/health").json()
        check("Mac app: /health reports version and whether calls are running",
              h.get("version") == "dev" and h.get("busy") is False)

        # --- the Mac app only answers its own browser
        check("Mac app: foreign Host refused (DNS-rebinding)", requests.get(app + "/", headers={"Host": "evil.example"}).status_code == 403)
        check("Mac app: cross-site form post refused",
              requests.post(app + "/backups/copied", headers={"Origin": "https://evil.example"}).status_code == 403)

        # --- upload
        with FIXTURE.open("rb") as f:
            r = mac.post(app + "/imports", files={"file": ("week1.csv", f, "text/csv")})
        check("upload: 9 parties imported", "Imported 9 parties for MR.TEST AGENT" in r.text)
        home = mac.get(app + "/").text
        ids = {name: int(pid) for pid, name in re.findall(
            r'name="party_ids" value="(\d+)".*?href="/parties/\d+">([^<]+)</a>', home, re.S)}
        check("queue: ALPHA, BETA, IOTA ready to call", sorted(ids) == ["ALPHA TEXTILES", "BETA FASHIONS", "IOTA KIDS"])

        # --- the relay guards the money and the webhook
        check("relay: no token -> refused", requests.get(relay + "/v1/balance").status_code == 401)
        check("relay: webhook with the wrong secret -> 404",
              requests.post(relay + "/webhook/sarvam/guess", json={"attempt_id": "x"}).status_code == 404)
        r = requests.post(relay + "/v1/calls", headers=client, json={
            "to_number": "+919812345678", "variables": {"customer_name": "X"},
            "metadata": {"call_ref": "free-ride"}, "test_mode": True})
        check("relay: free test call to an unregistered number refused", r.status_code == 403)
        check("Mac app: Rs 0 -> the review page blocks calling",
              "The balance is used up" in mac.post(app + "/batches/confirm", data={"party_ids": [ids["ALPHA TEXTILES"]]}).text)
        r = requests.post(relay + "/v1/calls", headers=client, json={
            "to_number": "+919000000001", "variables": {"customer_name": "X"}, "metadata": {"call_ref": "no-money"}})
        check("relay: real call at Rs 0 refused even if the Mac app is bypassed", r.status_code == 402)
        check("relay admin: cross-site top-up refused", requests.post(
            relay + "/admin/topups", data={"amount": "100"}, headers={**admin, "Origin": "https://evil.example"},
            allow_redirects=False).status_code == 403)
        r = requests.post(relay + "/admin/topups", data={"amount": "100", "note": "test"}, headers=admin)
        check("relay admin: top-up of Rs 100", "Added" in r.text and requests.get(relay + "/v1/balance", headers=client).json()["balance"] == 100)

        # --- a real call, end to end
        r = mac.post(app + "/batches", data={"party_ids": [ids["ALPHA TEXTILES"]]})
        check("Mac app: calling round started", "/batches/" in r.url and r.ok)
        sent = _wait(lambda: FakeSarvam.calls and FakeSarvam.calls[-1])
        check("relay dialled Sarvam with the key only it holds", bool(sent) and sent["key"] == "fake-key")
        if not sent:
            return
        body = sent["body"]
        v = body["app_config"]["agent_variables"]
        check("Sarvam got the party's own mobile", body["user_config"]["user_phone_number"] == "+919000000001")
        check("Sarvam got the variables in words", v["customer_name"] == "Alpha Textiles"
              and v["outstanding_amount"] == "forty five thousand rupees" and v["bill_count"] == "one"
              and v["oldest_days"] == "two months" and v["salesperson_name"] == "Test Agent")
        check("Sarvam will post results to the relay, with the secret",
              body["webhook_config"]["url"] == f"{relay}/webhook/sarvam/hook-secret")
        webhook = {"attempt_id": "fake-1", "status": "connected", "duration": 67,
                   "interaction_transcript": [{"role": "user", "en_text": "I will pay in five days",
                                               "indic_text": "पाँच दिन में कर दूँगा"}],
                   "output_agent_variables": {"call_disposition": "Promise to Pay", "promise_to_pay_date": "5 days",
                                              "call_summary": "Customer agreed to pay within five days."},
                   "webhook_config": body["webhook_config"]}
        r1 = requests.post(f"{relay}/webhook/sarvam/hook-secret", json=webhook).json()
        r2 = requests.post(f"{relay}/webhook/sarvam/hook-secret", json=webhook).json()
        check("relay: result stored; Sarvam's retry ignored", r1.get("matched") and not r1.get("duplicate") and r2.get("duplicate"))
        party = _wait(lambda: (t := mac.get(f"{app}/parties/{ids['ALPHA TEXTILES']}").text) and "Promised" in t and t, timeout=40)
        check("Mac app collected the result: promise + summary on the party page",
              bool(party) and "Customer agreed to pay within five days." in party and "पाँच दिन" in party)
        check("relay deleted its copy once the Mac had it",
              _wait(lambda: requests.get(relay + "/v1/results", headers=client).json()["results"] == [], timeout=15) is True)
        bal = requests.get(relay + "/v1/balance", headers=client).json()
        check("67 seconds charged as 2 minutes: Rs 100 -> Rs 91, once", bal["balance"] == 91 and bal["spent"] == 9)
        r = requests.post(relay + "/v1/calls", headers=client, json={
            "to_number": "+919999999999", "variables": {"customer_name": "X"},
            "metadata": {"call_ref": "other-mac-1"}, "test_mode": True})
        requests.post(f"{relay}/webhook/sarvam/hook-secret", json={
            "attempt_id": r.json().get("attempt_id"), "status": "connected", "duration": 10,
            "webhook_config": {"metadata": {"call_ref": "other-mac-1"}}})
        time.sleep(8)                                    # longer than the Mac's busy collection interval
        left = requests.get(relay + "/v1/results", headers=client, params={"refs": "other-mac-1"}).json()["results"]
        check("another Mac's result is left for that Mac, not taken", len(left) == 1)
        requests.post(relay + "/v1/results/ack", headers=client, json={"ids": [x["id"] for x in left]})
        check("Calls page shows the call and its cost", '<td class="num">₹9</td>' in mac.get(app + "/calls").text)

        # --- a test call: allowed to a registered number, never charged
        r = requests.post(relay + "/v1/calls", headers=client, json={
            "to_number": "+919999999999", "variables": {"customer_name": "X"},
            "metadata": {"call_ref": "test-1"}, "test_mode": True})
        requests.post(f"{relay}/webhook/sarvam/hook-secret", json={
            "attempt_id": r.json().get("attempt_id"), "status": "connected", "duration": 125,
            "webhook_config": {"metadata": {"call_ref": "test-1"}}})
        bal = requests.get(relay + "/v1/balance", headers=client).json()
        check("test call to a registered number: priced, not charged",
              r.ok and bal["balance"] == 91 and bal["test_spent"] == 13.5 + 4.5)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        sarvam.shutdown()
        for f in logs.values():
            f.close()
        if FAILED:
            for name in ("relay", "app"):
                tail = (WORK / f"{name}.log").read_text()[-2500:]
                print(f"\n--- {name} log (tail) ---\n{tail}")


def relay_hours() -> None:
    print("\n-- relay keeps India's calling hours on a UTC server")
    os.environ.update({"CALL_START_HOUR": "9", "CALL_END_HOUR": "21"})
    import importlib
    relay = importlib.import_module("relay.app")
    ist = relay.IST
    check("8:59 IST closed, 9:00 open", not relay.within_calling_hours(datetime(2026, 10, 2, 8, 59, tzinfo=ist))
          and relay.within_calling_hours(datetime(2026, 10, 2, 9, 0, tzinfo=ist)))
    check("21:00 IST closed", not relay.within_calling_hours(datetime(2026, 10, 2, 21, 0, tzinfo=ist)))
    check("03:30 UTC is 09:00 IST: open", relay.within_calling_hours(datetime(2026, 10, 2, 3, 30, tzinfo=timezone.utc)))
    check("16:00 UTC is 21:30 IST: closed", not relay.within_calling_hours(datetime(2026, 10, 2, 16, 0, tzinfo=timezone.utc)))
    check("TEST_NUMBERS accepted in any common format",
          {relay._e164(n) for n in ("+919876543210", "9876543210", "98765 43210", "+91 98765-43210", "919876543210")}
          == {"+919876543210"})


def bundle_and_updater() -> None:
    print("\n-- the Mac app bundle and its updater")
    relay = importlib.import_module("relay.app")
    relay.build_bundle.cache_clear()
    data, sha = relay.build_bundle()
    relay.build_bundle.cache_clear()
    check("bundle is reproducible (same code, same checksum)", relay.build_bundle()[1] == sha)
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    needed = {"app.py", "db.py", "relay_client.py", "requirements.txt", "templates/base.html",
              "static/style.css", "mac/launcher.py", "mac/uninstall.sh"}
    check("bundle has the app, pages, requirements and launcher", needed <= names, str(needed - names))
    leaked = [n for n in names if n.startswith(("relay/", "tests/", ".")) or n.endswith((".db", ".csv", ".env"))
              or n in ("checks.py", "check_parser.py", "render.yaml")]
    check("bundle has no relay code, tests, data or settings", not leaked, str(leaked))

    home = WORK / "mac-home"
    os.environ["AURA_HOME"] = str(home)
    spec = importlib.util.spec_from_file_location("launcher", ROOT / "mac" / "launcher.py")
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    L.VERSIONS.mkdir(parents=True)
    (home / ".env").write_text("RELAY_URL=https://relay.example\nRELAY_TOKEN=t\nPORT=8765\n")

    def bundle_with(extra: str) -> tuple[bytes, str]:
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as out:
            for n in src.namelist():
                out.writestr(n, src.read(n))
            out.writestr("CHANGELOG.txt", extra)
        return buf.getvalue(), hashlib.sha256(buf.getvalue()).hexdigest()

    v1 = L.unpack(data, sha)
    L.switch(v1)
    check("installed version unpacked, marked and current",
          L.current_version() == sha[:16] and (L.VERSIONS / v1 / "VERSION").read_text().strip() == v1
          and (L.CURRENT / "app.py").exists())
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../escape.txt", "x")
    try:
        L.unpack(evil.getvalue(), "e" * 64)
        check("bundle that writes outside its folder is refused", False)
    except ValueError:
        check("bundle that writes outside its folder is refused", not (L.VERSIONS.parent / "escape.txt").exists())

    class FakeApp:
        def __init__(self, healthy=True): self.healthy, self.starts = healthy, []
        def start(self): self.starts.append(L.current_version())
        def stop(self): pass
        def running(self): return True
        def wait_healthy(self, timeout=0): return self.healthy(L.current_version()) if callable(self.healthy) else self.healthy

    serve = {}
    L.fetch = lambda path, timeout=0: ((json.dumps(serve["info"]).encode(), {}) if path.endswith("/version")
                                       else (serve["data"], {"X-Bundle-SHA256": serve["sent"]}))
    L.pip_install = lambda version: True
    idle, busy = {"ok": True, "busy": False}, {"ok": True, "busy": True}

    def offer(blob, digest, sent=None):
        serve.update(info={"version": digest[:16], "sha256": digest}, data=blob, sent=sent or digest)

    state = {"current": v1, "previous": None, "bad": []}
    d2, s2 = bundle_with("v2")
    offer(d2, s2)
    L.health = lambda timeout=0: busy
    check("update waits while calls are running", L.maybe_update(FakeApp(), state) == L.BUSY_RETRY
          and L.current_version() == v1)
    L.health = lambda timeout=0: idle
    offer(d2, s2, sent="0" * 64)
    check("update with a bad checksum is discarded", L.maybe_update(FakeApp(), state) == L.BUSY_RETRY
          and L.current_version() == v1)
    offer(d2, s2)
    L.maybe_update(FakeApp(), state)
    check("update switches when idle; previous kept for rollback",
          L.current_version() == s2[:16] and state["previous"] == v1 and (L.VERSIONS / v1).exists())
    d3, s3 = bundle_with("v3 is broken")
    offer(d3, s3)
    broken = FakeApp(healthy=lambda version: version != s3[:16])
    L.maybe_update(broken, state)
    check("a version that won't start is rolled back and marked bad",
          L.current_version() == s2[:16] and s3[:16] in state["bad"])
    before = L.current_version()
    L.maybe_update(FakeApp(), state)
    check("a bad version is never retried", L.current_version() == before)


if __name__ == "__main__":
    try:
        self_checks()
        data_rules()
        database()
        relay_hours()
        bundle_and_updater()
        end_to_end()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print("\nPASS" if not FAILED else f"\n{len(FAILED)} CHECK(S) FAILED: {FAILED}")
    sys.exit(1 if FAILED else 0)

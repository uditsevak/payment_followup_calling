"""SQLite persistence. See PARSER_NOTES.md §5.

An import is a snapshot, never an overwrite.
    Persist across imports: parties (phones, staff flags, notes), call_attempts, promises.
    Rewritten per import:   documents, party_snapshots.

Imports are scoped per salesperson: one export covers one salesperson, so uploading
salesperson A's file never deactivates B's import or closes B's promises.
"""
from __future__ import annotations
import dataclasses
import json
import math
import os
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import config
import parse
import schedule
import snapshot

DB_PATH = os.getenv("DB_PATH") or str(config.DATA_DIR / "aura.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY,
    salesperson TEXT NOT NULL,
    export_date TEXT,
    filename TEXT,
    uploaded_at TEXT NOT NULL,
    warnings TEXT NOT NULL DEFAULT '[]',
    party_count INTEGER NOT NULL DEFAULT 0,
    document_count INTEGER NOT NULL DEFAULT 0,
    total_outstanding REAL NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS parties (
    id INTEGER PRIMARY KEY,
    name_key TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    area TEXT NOT NULL DEFAULT '',
    salesperson TEXT NOT NULL DEFAULT '',
    phones TEXT NOT NULL DEFAULT '[]',          -- [{number, kind, source: file|staff}]
    primary_phone TEXT,
    do_not_call INTEGER NOT NULL DEFAULT 0,
    manual_hold INTEGER NOT NULL DEFAULT 0,
    disputed INTEGER NOT NULL DEFAULT 0,
    hold_reason TEXT,
    snooze_until TEXT,
    notes TEXT NOT NULL DEFAULT '',
    first_seen_import INTEGER,
    last_seen_import INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES imports(id),
    party_id INTEGER NOT NULL REFERENCES parties(id),
    tp TEXT NOT NULL,
    bill_no TEXT,
    fy TEXT,
    bill_date TEXT,
    outst REAL NOT NULL,
    days_due INTEGER,
    age_days INTEGER,
    comments TEXT
);
CREATE INDEX IF NOT EXISTS documents_party ON documents(import_id, party_id);
CREATE TABLE IF NOT EXISTS party_snapshots (
    import_id INTEGER NOT NULL REFERENCES imports(id),
    party_id INTEGER NOT NULL REFERENCES parties(id),
    net_outstanding REAL,
    gross_outstanding REAL,
    overdue_amount REAL,
    not_yet_due_amount REAL,
    collectable_amount REAL,
    oldest_days INTEGER,
    newest_days INTEGER,
    weighted_avg_days REAL,
    open_bill_count INTEGER,
    overdue_bill_count INTEGER,
    has_credit_notes INTEGER,
    credit_note_value REAL,
    max_single_bill REAL,
    oldest_bill_ref TEXT,
    bucket TEXT,
    tone TEXT,
    age_weight REAL,
    priority_score REAL,
    exclusion_reasons TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (import_id, party_id)
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    size INTEGER NOT NULL,
    status TEXT NOT NULL,                        -- running | done | cancelled | interrupted
    test_number TEXT NOT NULL DEFAULT '',        -- non-empty = test mode: every call dials this
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS call_attempts (
    id INTEGER PRIMARY KEY,
    party_id INTEGER NOT NULL REFERENCES parties(id),
    import_id INTEGER REFERENCES imports(id),    -- the snapshot the call quoted
    batch_id INTEGER REFERENCES batches(id),
    position INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                        -- queued | skipped | dialing | completed | no_result | failed
    skip_reason TEXT,
    test_mode INTEGER NOT NULL DEFAULT 0,
    dialed_number TEXT,
    attempt_id TEXT UNIQUE,                      -- Sarvam's id
    call_ref TEXT UNIQUE,                        -- ours, echoed back in webhook metadata
    variables TEXT,
    outcome TEXT,
    disposition TEXT,
    promise_date TEXT,
    summary TEXT,
    transcript TEXT,                             -- [{role, en, indic}]
    call_status TEXT,
    duration REAL,
    cost REAL,                                   -- rupees, as charged by the relay
    raw_payload TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    dialed_at TEXT,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS attempts_party ON call_attempts(party_id, id);
CREATE INDEX IF NOT EXISTS attempts_status ON call_attempts(status);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS promises (
    id INTEGER PRIMARY KEY,
    party_id INTEGER NOT NULL REFERENCES parties(id),
    call_attempt_id INTEGER REFERENCES call_attempts(id),
    promised_date TEXT NOT NULL,
    amount REAL NOT NULL,                        -- collectable amount when promised
    test_mode INTEGER NOT NULL DEFAULT 0,        -- test-mode promises are shown, never reconciled
    status TEXT NOT NULL DEFAULT 'open',         -- open | kept | broken
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by_import INTEGER REFERENCES imports(id)
);
"""

_JSON_COLS = {"phones", "warnings", "exclusion_reasons", "transcript", "variables", "raw_payload"}
_SNAPSHOT_COLS = [f.name for f in dataclasses.fields(snapshot.Snapshot) if f.name != "name_key"]
_ATTEMPT_EDITABLE = {"status", "skip_reason", "test_mode", "dialed_number", "attempt_id", "call_ref",
                     "variables", "outcome", "disposition", "promise_date", "summary", "transcript",
                     "call_status", "duration", "cost", "raw_payload", "error", "dialed_at", "completed_at"}
_PARTY_EDITABLE = {"do_not_call", "manual_hold", "disputed", "hold_reason", "snooze_until", "notes",
                   "primary_phone"}
_COUNTED = ("dialing", "completed", "no_result")  # attempts that reached the phone network


class ImportRejected(ValueError):
    """The upload can't be imported; the message is shown to the user."""


# ------------------------------------------------------------------------ plumbing
def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")    # web requests + batch worker thread
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# ---------------------------------------------------------------- upgrades
# New tables need no step: SCHEMA creates them. A step is only for changing an existing table.
# Append steps; never edit or reorder old ones. Each runs once per database, after a backup of
# the database as it was, and must be safe to re-run (a crash can stop it half way).
def _m1_call_cost(conn: sqlite3.Connection) -> None:
    """Per-call cost. Calls made before billing existed are priced at today's rate."""
    if "cost" in {r["name"] for r in conn.execute("PRAGMA table_info(call_attempts)")}:
        return
    try:
        conn.execute("ALTER TABLE call_attempts ADD COLUMN cost REAL")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):             # another connection got there first
            raise
    for r in conn.execute("SELECT id, duration FROM call_attempts WHERE status='completed'").fetchall():
        conn.execute("UPDATE call_attempts SET cost=? WHERE id=?", (call_cost(r["duration"]), r["id"]))


MIGRATIONS = (_m1_call_cost,)


def _migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= len(MIGRATIONS):
        return
    if conn.execute("SELECT EXISTS(SELECT 1 FROM parties)").fetchone()[0]:
        backup_now(conn, f"before-upgrade-v{version + 1}")
    for number, step in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            step(conn)
            conn.execute(f"PRAGMA user_version = {number}")


# ---------------------------------------------------------------- backups
def backup_now(conn: sqlite3.Connection, label: str = "daily") -> Path:
    """A consistent copy of the whole database, safe while the app is running."""
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = config.BACKUP_DIR / f"aura-{datetime.now():%Y-%m-%d-%H%M%S}-{label}.db"
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()
    _prune_backups()
    return dest


def _prune_backups() -> None:
    """Keep the newest BACKUPS_KEPT daily copies and the newest 5 pre-upgrade copies."""
    files = sorted(config.BACKUP_DIR.glob("aura-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)
    daily = [f for f in files if f.name.endswith("-daily.db")]
    upgrade = [f for f in files if "-before-upgrade-" in f.name]
    for f in daily[config.BACKUPS_KEPT:] + upgrade[5:]:
        f.unlink(missing_ok=True)


def newest_backup_time() -> datetime | None:
    files = list(config.BACKUP_DIR.glob("aura-*.db")) if config.BACKUP_DIR.exists() else []
    return datetime.fromtimestamp(max(f.stat().st_mtime for f in files)) if files else None


def get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO settings(key, value) VALUES (?,?)"
                     " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _ts(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _encode(v):
    return json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in _JSON_COLS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def _rows(cursor) -> list[dict]:
    return [_row(r) for r in cursor]


# ------------------------------------------------------------------------- import
def import_export(conn: sqlite3.Connection, path: str, filename: str,
                  now: datetime | None = None) -> dict:
    """Parse an export and store it as a new snapshot. Returns a summary for the UI."""
    result = parse.parse(path)
    if not result.parties:
        raise ImportRejected("No parties found. Is this Softcon's 'Outstanding Payment Details' export?")
    if len(result.salespersons) > 1:
        raise ImportRejected(f"This file covers {len(result.salespersons)} salespersons "
                             f"({', '.join(result.salespersons)}). Upload one salesperson's export at a time.")
    salesperson = result.salespersons[0] if result.salespersons else "UNKNOWN"
    as_of = result.export_date or (now or datetime.now()).date()
    ts = _ts(now)

    with conn:
        import_id = conn.execute(
            "INSERT INTO imports(salesperson, export_date, filename, uploaded_at, warnings, party_count,"
            " document_count, total_outstanding, active) VALUES (?,?,?,?,?,?,?,?,1)",
            (salesperson, result.export_date.isoformat() if result.export_date else None, filename, ts,
             json.dumps(result.warnings), len(result.parties),
             sum(len(p.documents) for p in result.parties),
             round(sum(p.document_total for p in result.parties), 2))).lastrowid
        conn.execute("UPDATE imports SET active=0 WHERE salesperson=? AND id<>?", (salesperson, import_id))

        snaps: dict[int, snapshot.Snapshot] = {}
        for p in result.parties:
            if not p.salesperson:
                p = dataclasses.replace(p, salesperson=salesperson)
            party_id, phones = _upsert_party(conn, p, import_id, ts)
            conn.executemany(
                "INSERT INTO documents(import_id, party_id, tp, bill_no, fy, bill_date, outst, days_due,"
                " age_days, comments) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(import_id, party_id, d.tp, d.bill_no, d.fy,
                  d.bill_date.isoformat() if d.bill_date else None, d.outst, d.days_due,
                  d.age_days(result.export_date), d.comments) for d in p.documents])
            # callability uses the MERGED phone list, so a staff-added number counts
            merged = dataclasses.replace(p, phones=[parse.Phone(x["number"], x["kind"]) for x in phones])
            s = snapshot.build(merged)  # data-only; staff flags are applied at query time
            conn.execute(
                f"INSERT INTO party_snapshots(import_id, party_id, {', '.join(_SNAPSHOT_COLS)})"
                f" VALUES (?,?,{','.join('?' * len(_SNAPSHOT_COLS))})",
                [import_id, party_id] + [_encode(getattr(s, c)) for c in _SNAPSHOT_COLS])
            snaps[party_id] = s

        promise_counts = _reconcile_promises(conn, salesperson, snaps, as_of, import_id, ts)

    return {
        "import_id": import_id,
        "salesperson": salesperson,
        "export_date": result.export_date,
        "warnings": result.warnings,
        "parties": len(result.parties),
        "promises": promise_counts,
        "diff": import_diff(conn, import_id),
    }


def _upsert_party(conn, p: parse.Party, import_id: int, ts: str) -> tuple[int, list[dict]]:
    file_phones = [{"number": x.number, "kind": x.kind, "source": "file"} for x in p.phones]
    row = conn.execute("SELECT id, phones, primary_phone FROM parties WHERE name_key=?",
                       (p.name_key,)).fetchone()
    if row is None:
        party_id = conn.execute(
            "INSERT INTO parties(name_key, display_name, area, salesperson, phones, primary_phone,"
            " first_seen_import, last_seen_import, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (p.name_key, p.display_name, p.area, p.salesperson, json.dumps(file_phones),
             p.primary_phone, import_id, import_id, ts, ts)).lastrowid
        return party_id, file_phones

    # phone lists MERGE: a number staff typed in survives a re-import where the source is blank
    phones = json.loads(row["phones"])
    known = {x["number"] for x in phones}
    phones += [x for x in file_phones if x["number"] not in known]
    # primary is only auto-set when none is chosen yet
    primary = row["primary_phone"] or parse.pick_primary_phone(
        [parse.Phone(x["number"], x["kind"]) for x in phones])
    conn.execute(
        "UPDATE parties SET display_name=?, area=?, salesperson=?, phones=?, primary_phone=?,"
        " last_seen_import=?, updated_at=? WHERE id=?",
        (p.display_name, p.area, p.salesperson, json.dumps(phones), primary, import_id, ts, row["id"]))
    return row["id"], phones


def _reconcile_promises(conn, salesperson: str, snaps: dict[int, snapshot.Snapshot],
                        as_of: date, import_id: int, ts: str) -> dict:
    """Close out open promises for THIS salesperson's parties.

    kept   - nothing collectable left, OR the party vanished from the export (paid in full)
    broken - promised date passed as of the export date and money is still collectable
    """
    rows = conn.execute(
        "SELECT pr.id, pr.party_id, pr.promised_date FROM promises pr JOIN parties pa ON pa.id=pr.party_id"
        " WHERE pr.status='open' AND pr.test_mode=0 AND pa.salesperson=?", (salesperson,)).fetchall()
    kept = broken = 0
    for r in rows:
        s = snaps.get(r["party_id"])
        if s is None or s.collectable_amount <= 0:
            status = "kept"
        elif date.fromisoformat(r["promised_date"]) < as_of:
            status = "broken"
        else:
            continue
        conn.execute("UPDATE promises SET status=?, resolved_at=?, resolved_by_import=? WHERE id=?",
                     (status, ts, import_id, r["id"]))
        kept += status == "kept"
        broken += status == "broken"
    return {"kept": kept, "broken": broken, "still_open": len(rows) - kept - broken}


def import_diff(conn, import_id: int) -> dict | None:
    """Compare an import with the previous one for the same salesperson."""
    imp = conn.execute("SELECT salesperson FROM imports WHERE id=?", (import_id,)).fetchone()
    if imp is None:
        return None
    prev = conn.execute("SELECT id FROM imports WHERE salesperson=? AND id<? ORDER BY id DESC LIMIT 1",
                        (imp["salesperson"], import_id)).fetchone()
    if prev is None:
        return None

    def nets(iid):
        return {r["party_id"]: r["net_outstanding"] for r in
                conn.execute("SELECT party_id, net_outstanding FROM party_snapshots WHERE import_id=?", (iid,))}

    old, new = nets(prev["id"]), nets(import_id)
    names = {r["id"]: r["display_name"] for r in conn.execute("SELECT id, display_name FROM parties")}
    cleared, reduced, increased, added = [], [], [], []
    collected = 0.0
    for pid, before in old.items():
        after = new.get(pid)
        if before <= 0:
            continue                                  # they were owed money, not owing it
        item = {"party_id": pid, "name": names.get(pid, "?"), "before": before, "after": after}
        if after is None or after <= 0:
            cleared.append(item)
            collected += before - max(after or 0.0, 0.0)
        elif after < before - 0.5:
            reduced.append(item)
            collected += before - after
        elif after > before + 0.5:
            increased.append(item)
    for pid, after in new.items():
        if pid not in old:
            added.append({"party_id": pid, "name": names.get(pid, "?"), "before": None, "after": after})
    return {"previous_import_id": prev["id"], "cleared": cleared, "reduced": reduced,
            "increased": increased, "new": added, "total_collected": round(collected, 2)}


def import_stats(conn, import_id: int) -> dict:
    """Totals, buckets and promise outcomes for one upload (data-only, before staff flags)."""
    t = conn.execute(
        "SELECT COUNT(*) AS parties, SUM(net_outstanding) AS net, SUM(overdue_amount) AS overdue,"
        " SUM(collectable_amount) AS collectable, SUM(exclusion_reasons='[]') AS callable,"
        " SUM(net_outstanding < 0) AS owes_customer FROM party_snapshots WHERE import_id=?",
        (import_id,)).fetchone()
    buckets = {r["bucket"]: r["n"] for r in conn.execute(
        "SELECT bucket, COUNT(*) AS n FROM party_snapshots WHERE import_id=? GROUP BY bucket", (import_id,))}
    promises = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM promises WHERE resolved_by_import=? GROUP BY status", (import_id,))}
    return {**dict(t), "buckets": buckets, "promises": promises}


# ------------------------------------------------------------------------ queries
def list_imports(conn) -> list[dict]:
    return _rows(conn.execute("SELECT * FROM imports ORDER BY id DESC"))


def get_import(conn, import_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM imports WHERE id=?", (import_id,)).fetchone())


def get_party(conn, party_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM parties WHERE id=?", (party_id,)).fetchone())


def call_history(conn, party_id: int, test_mode: bool, now: datetime,
                 window_days: int) -> tuple[list[dict], list[dict]]:
    """Earlier completed calls and promises for the agent's briefing (history.py), oldest first.

    Test calls only see test history and real calls only real history.
    """
    since = _ts(now - timedelta(days=window_days))
    attempts = _rows(conn.execute(
        "SELECT dialed_at, outcome, promise_date, summary FROM call_attempts WHERE party_id=?"
        " AND test_mode=? AND status='completed' AND dialed_at >= ? ORDER BY dialed_at",
        (party_id, int(test_mode), since)))
    promises = _rows(conn.execute(
        "SELECT promised_date, status FROM promises WHERE party_id=? AND test_mode=? AND created_at >= ?"
        " ORDER BY id", (party_id, int(test_mode), since)))
    return attempts, promises


def snapshot_for(conn, import_id: int, party_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM party_snapshots WHERE import_id=? AND party_id=?",
                             (import_id, party_id)).fetchone())


def current_rows(conn, party_id: int | None = None) -> list[dict]:
    """Party + its snapshot from the active import (newest first if it appears in two)."""
    sql = ("SELECT pa.*, s.*, pa.id AS party_id, i.export_date"
           " FROM parties pa JOIN party_snapshots s ON s.party_id = pa.id"
           " JOIN imports i ON i.id = s.import_id AND i.active = 1")
    params: tuple = ()
    if party_id is not None:
        sql += " WHERE pa.id = ?"
        params = (party_id,)
    seen, out = set(), []
    for r in _rows(conn.execute(sql + " ORDER BY i.id DESC", params)):
        if r["party_id"] not in seen:
            seen.add(r["party_id"])
            out.append(r)
    return out


def _annotate(conn, rows: list[dict], now: datetime, ignore_attempt_id: int | None = None) -> None:
    """Attach query-time exclusion reasons and `callable` to each row."""
    if not rows:
        return
    horizon = now - timedelta(days=max(config.COOLDOWN_DAYS, config.NO_DATE_CALLBACK_DAYS,
                                       config.ATTEMPT_WINDOW_DAYS))
    attempts, promises = defaultdict(list), defaultdict(list)
    for a in conn.execute("SELECT id, party_id, status, test_mode, dialed_at, outcome FROM call_attempts"
                          " WHERE status IN ('queued','dialing') OR dialed_at >= ?", (_ts(horizon),)):
        attempts[a["party_id"]].append(dict(a))
    for p in conn.execute("SELECT party_id, status, test_mode, promised_date FROM promises"
                          " WHERE status='open' AND test_mode=0"):
        promises[p["party_id"]].append(dict(p))
    for r in rows:
        r["reasons"] = schedule.effective_reasons(r, attempts[r["party_id"]], promises[r["party_id"]],
                                                  now, ignore_attempt_id)
        r["callable"] = not r["reasons"]


def queue(conn, now: datetime | None = None) -> list[dict]:
    """Every party in the current exports: callable first, then by priority."""
    now = now or datetime.now()
    rows = current_rows(conn)
    _annotate(conn, rows, now)
    rows.sort(key=lambda r: (not r["callable"], -(r["priority_score"] or 0)))
    return rows


def reasons_for_party(conn, party_id: int, now: datetime | None = None,
                      ignore_attempt_id: int | None = None) -> list[str]:
    rows = current_rows(conn, party_id)
    if not rows:
        return ["not_in_current_export"]
    _annotate(conn, rows, now or datetime.now(), ignore_attempt_id)
    return rows[0]["reasons"]


def kpis(conn, rows: list[dict]) -> dict:
    counts = {r["status"]: r["n"] for r in
              conn.execute("SELECT status, COUNT(*) AS n FROM promises WHERE test_mode=0 GROUP BY status")}
    kept, broken = counts.get("kept", 0), counts.get("broken", 0)
    callable_rows = [r for r in rows if r["callable"]]
    return {
        "parties": len(rows),
        "collectable": sum(r["collectable_amount"] or 0 for r in rows),
        "overdue": sum(r["overdue_amount"] or 0 for r in rows),
        "net": sum(r["net_outstanding"] or 0 for r in rows),
        "callable": len(callable_rows),
        "callable_collectable": sum(r["collectable_amount"] or 0 for r in callable_rows),
        "owes_customer": sum(-(r["net_outstanding"] or 0) for r in rows if (r["net_outstanding"] or 0) < 0),
        "promises_open": counts.get("open", 0),
        "promises_kept": kept,
        "promises_broken": broken,
        "kept_rate": round(100 * kept / (kept + broken)) if kept + broken else None,
    }


def party_detail(conn, party_id: int, now: datetime | None = None) -> dict | None:
    party = get_party(conn, party_id)
    if party is None:
        return None
    rows = current_rows(conn, party_id)
    snap = rows[0] if rows else None
    if snap:
        _annotate(conn, rows, now or datetime.now())
    documents = _rows(conn.execute(
        "SELECT * FROM documents WHERE party_id=? AND import_id=?"
        " ORDER BY days_due IS NULL, days_due DESC, bill_date", (party_id, snap["import_id"]))) if snap else []
    return {
        "party": party,
        "snapshot": snap,
        "reasons": snap["reasons"] if snap else ["not_in_current_export"],
        "documents": documents,
        "attempts": _rows(conn.execute("SELECT * FROM call_attempts WHERE party_id=? AND status<>'queued'"
                                       " ORDER BY id DESC", (party_id,))),
        "promises": _rows(conn.execute("SELECT * FROM promises WHERE party_id=? ORDER BY id DESC",
                                       (party_id,))),
        "history": _rows(conn.execute(
            "SELECT i.id AS import_id, i.export_date, i.uploaded_at, s.net_outstanding, s.collectable_amount,"
            " s.overdue_amount, s.bucket FROM party_snapshots s JOIN imports i ON i.id=s.import_id"
            " WHERE s.party_id=? ORDER BY i.id", (party_id,))),
    }


# ------------------------------------------------------------------- staff edits
def update_party(conn, party_id: int, **fields) -> None:
    bad = set(fields) - _PARTY_EDITABLE
    if bad:
        raise ValueError(f"not editable: {bad}")
    if not fields:
        return
    with conn:
        conn.execute(f"UPDATE parties SET {', '.join(f'{k}=?' for k in fields)}, updated_at=? WHERE id=?",
                     [*fields.values(), _ts(), party_id])


def add_phone(conn, party_id: int, raw: str) -> parse.Phone:
    phone = parse.normalize_phone(raw)
    if phone is None:
        raise ValueError("That doesn't look like a phone number.")
    party = get_party(conn, party_id)
    if party is None:
        raise ValueError("Unknown party.")
    phones = party["phones"]
    if all(x["number"] != phone.number for x in phones):
        phones.append({"number": phone.number, "kind": phone.kind, "source": "staff"})
    primary = party["primary_phone"] or (phone.number if phone.kind == "mobile" else None)
    with conn:
        conn.execute("UPDATE parties SET phones=?, primary_phone=?, updated_at=? WHERE id=?",
                     (json.dumps(phones), primary, _ts(), party_id))
    return phone


# ------------------------------------------------------------- batches + attempts
def create_batch(conn, party_ids, test_number: str = "", now: datetime | None = None,
                 validate: bool = True) -> int:
    """Queue one attempt per party, in priority order. Raises ValueError with a user message."""
    now = now or datetime.now()
    ids = list(dict.fromkeys(int(p) for p in party_ids))
    if not ids:
        raise ValueError("Select at least one party.")
    if len(ids) > config.MAX_BATCH_SIZE:
        raise ValueError(f"At most {config.MAX_BATCH_SIZE} parties per batch.")
    rows = {r["party_id"]: r for r in queue(conn, now)}
    if any(p not in rows for p in ids):
        raise ValueError("Some selected parties are not in the current export. Reload the queue.")
    if validate:
        blocked = [rows[p]["display_name"] for p in ids if not rows[p]["callable"]]
        if blocked:
            raise ValueError("Not callable right now: " + ", ".join(blocked))
    chosen = sorted((rows[p] for p in ids), key=lambda r: -(r["priority_score"] or 0))
    ts = _ts(now)
    with conn:
        batch_id = conn.execute("INSERT INTO batches(created_at, size, status, test_number)"
                                " VALUES (?,?,'running',?)", (ts, len(chosen), test_number)).lastrowid
        conn.executemany(
            "INSERT INTO call_attempts(party_id, import_id, batch_id, position, status, test_mode, created_at)"
            " VALUES (?,?,?,?,'queued',?,?)",
            [(r["party_id"], r["import_id"], batch_id, i, int(bool(test_number)), ts)
             for i, r in enumerate(chosen)])
    return batch_id


def get_batch(conn, batch_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())


def batch_detail(conn, batch_id: int) -> dict | None:
    batch = get_batch(conn, batch_id)
    if batch is None:
        return None
    attempts = _rows(conn.execute(
        "SELECT a.*, pa.display_name FROM call_attempts a JOIN parties pa ON pa.id=a.party_id"
        " WHERE a.batch_id=? ORDER BY a.position", (batch_id,)))
    counts = defaultdict(int)
    for a in attempts:
        counts[a["status"]] += 1
    return {"batch": batch, "attempts": attempts, "counts": dict(counts)}


def list_batches(conn, limit: int = 20) -> list[dict]:
    return _rows(conn.execute(
        "SELECT b.*, SUM(a.status='completed') AS completed, SUM(a.status='skipped') AS skipped,"
        " SUM(a.status IN ('queued','dialing')) AS pending FROM batches b"
        " LEFT JOIN call_attempts a ON a.batch_id=b.id GROUP BY b.id ORDER BY b.id DESC LIMIT ?", (limit,)))


def next_queued(conn, batch_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM call_attempts WHERE batch_id=? AND status='queued'"
                             " ORDER BY position LIMIT 1", (batch_id,)).fetchone())


def count_dialing(conn, batch_id: int | None = None) -> int:
    if batch_id is None:
        return conn.execute("SELECT COUNT(*) FROM call_attempts WHERE status='dialing'").fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM call_attempts WHERE status='dialing' AND batch_id=?",
                        (batch_id,)).fetchone()[0]


def mark_attempt(conn, attempt_pk: int, only_if_status: tuple[str, ...] | None = None, **fields) -> bool:
    """Update an attempt. With only_if_status, updates atomically only from those statuses."""
    bad = set(fields) - _ATTEMPT_EDITABLE
    if bad:
        raise ValueError(f"not editable: {bad}")
    sql = f"UPDATE call_attempts SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?"
    params = [_encode(v) for v in fields.values()] + [attempt_pk]
    if only_if_status:
        sql += f" AND status IN ({','.join('?' * len(only_if_status))})"
        params += list(only_if_status)
    with conn:
        return conn.execute(sql, params).rowcount > 0


def skip_attempt(conn, attempt_pk: int, reason: str, now: datetime | None = None) -> None:
    mark_attempt(conn, attempt_pk, only_if_status=("queued",), status="skipped", skip_reason=reason,
                 completed_at=_ts(now))


def awaiting_results(conn, days: int = 30) -> list[str]:
    """call_refs of calls placed from this Mac whose result hasn't arrived (ringing, or timed out)."""
    since = _ts(datetime.now() - timedelta(days=days))
    return [r[0] for r in conn.execute(
        "SELECT call_ref FROM call_attempts WHERE status IN ('dialing','no_result') AND call_ref IS NOT NULL"
        " AND dialed_at >= ? ORDER BY id", (since,))]


def find_attempt(conn, attempt_id: str = "", call_ref: str = "") -> dict | None:
    for col, val in (("attempt_id", attempt_id), ("call_ref", call_ref)):
        if val:
            r = conn.execute(f"SELECT * FROM call_attempts WHERE {col}=?", (val,)).fetchone()
            if r:
                return _row(r)
    return None


def expire_stale_dialing(conn, now: datetime | None = None) -> int:
    """Calls whose webhook never arrived. A late webhook can still complete them."""
    now = now or datetime.now()
    cutoff = _ts(now - timedelta(minutes=config.NO_RESULT_TIMEOUT_MINUTES))
    with conn:
        return conn.execute("UPDATE call_attempts SET status='no_result', completed_at=?"
                            " WHERE status='dialing' AND dialed_at < ?", (_ts(now), cutoff)).rowcount


def finish_batch(conn, batch_id: int, status: str, now: datetime | None = None) -> None:
    with conn:
        conn.execute("UPDATE batches SET status=?, finished_at=? WHERE id=? AND status='running'",
                     (status, _ts(now), batch_id))


def cancel_batch(conn, batch_id: int, now: datetime | None = None) -> None:
    ts = _ts(now)
    with conn:
        conn.execute("UPDATE batches SET status='cancelled', finished_at=? WHERE id=? AND status='running'",
                     (ts, batch_id))
        conn.execute("UPDATE call_attempts SET status='skipped', skip_reason='cancelled', completed_at=?"
                     " WHERE batch_id=? AND status='queued'", (ts, batch_id))


def interrupt_unfinished(conn, now: datetime | None = None) -> int:
    """On app start: batches left running by a previous process never auto-resume."""
    ts = _ts(now)
    with conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM batches WHERE status='running'")]
        for bid in ids:
            conn.execute("UPDATE batches SET status='interrupted', finished_at=? WHERE id=?", (ts, bid))
            conn.execute("UPDATE call_attempts SET status='skipped', skip_reason='app restarted',"
                         " completed_at=? WHERE batch_id=? AND status='queued'", (ts, bid))
    return len(ids)


def create_promise(conn, party_id: int, call_attempt_pk: int, promised_date: date, amount: float,
                   test_mode: bool) -> None:
    with conn:
        conn.execute("INSERT INTO promises(party_id, call_attempt_id, promised_date, amount, test_mode,"
                     " status, created_at) VALUES (?,?,?,?,?,'open',?)",
                     (party_id, call_attempt_pk, promised_date.isoformat(), amount, int(test_mode), _ts()))


# ------------------------------------------------------------------ billing
# The top-ups come from the relay (relay_client.balance); the cost of each call is kept here.
def billed_minutes(duration: float | None) -> int:
    """Charged per STARTED minute, like Sarvam bills: 67 seconds = 2 minutes. No talk time, no charge."""
    return math.ceil(duration / 60) if duration and duration > 0 else 0


def call_cost(duration: float | None) -> float:
    return round(billed_minutes(duration) * config.COST_PER_MINUTE, 2)


def spent(conn) -> tuple[float, float]:
    """(real, test) rupees spent on calls recorded here. Only real calls use up the balance."""
    real, test = conn.execute("SELECT COALESCE(SUM(CASE WHEN test_mode=0 THEN cost END), 0),"
                              " COALESCE(SUM(CASE WHEN test_mode=1 THEN cost END), 0) FROM call_attempts").fetchone()
    return round(real, 2), round(test, 2)


def spend_by_month(conn) -> list[dict]:
    """Real calls per month, newest first: [{label, calls, minutes, cost}]."""
    months: dict[str, dict] = {}
    for dialed_at, duration, cost in conn.execute(
            "SELECT dialed_at, duration, cost FROM call_attempts"
            " WHERE test_mode=0 AND cost IS NOT NULL AND dialed_at IS NOT NULL ORDER BY dialed_at DESC"):
        m = months.setdefault(dialed_at[:7], {"label": datetime.strptime(dialed_at[:7], "%Y-%m").strftime("%b %Y"),
                                              "calls": 0, "minutes": 0, "cost": 0.0})
        m["calls"] += 1
        m["minutes"] += billed_minutes(duration)
        m["cost"] = round(m["cost"] + cost, 2)
    return list(months.values())


def calls(conn, date_from: str = "", date_to: str = "", q: str = "", outcome: str = "",
          salesperson: str = "", mode: str = "all") -> list[dict]:
    """Calls that reached the phone network, newest first, for the Calls page filters."""
    where = ["a.status IN ('dialing','completed','no_result')"]
    params: list = []
    if date_from:
        where.append("date(a.dialed_at) >= ?"); params.append(date_from)
    if date_to:
        where.append("date(a.dialed_at) <= ?"); params.append(date_to)
    if q:
        where.append("p.display_name LIKE ?"); params.append(f"%{q}%")
    if outcome:
        where.append("a.outcome = ?"); params.append(outcome)
    if salesperson:
        where.append("p.salesperson = ?"); params.append(salesperson)
    if mode in ("real", "test"):
        where.append("a.test_mode = ?"); params.append(int(mode == "test"))
    return _rows(conn.execute(
        "SELECT a.id, a.party_id, a.dialed_at, a.status, a.outcome, a.promise_date, a.summary, a.duration,"
        " a.cost, a.test_mode, p.display_name, p.salesperson FROM call_attempts a"
        f" JOIN parties p ON p.id = a.party_id WHERE {' AND '.join(where)} ORDER BY a.dialed_at DESC", params))


def salespersons(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT salesperson FROM parties WHERE salesperson <> ''"
                                       " ORDER BY salesperson")]

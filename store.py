"""SQLite state: the call-attempt log + per-client follow-up state.

Only OUR state lives here (attempts, promises, transcripts). Who still owes is
answered fresh by each day's export, so there is no "paid" bookkeeping.
"""
from __future__ import annotations
import sqlite3
from datetime import date

import schedule as sched

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT,
    attempt_at TEXT NOT NULL,      -- ISO date
    attempt_no INTEGER,
    outcome TEXT,
    promise_date TEXT,             -- ISO date or NULL
    transcript TEXT
);
CREATE TABLE IF NOT EXISTS pending (
    attempt_id TEXT PRIMARY KEY,   -- Sarvam's id for the dialled call (end-of-call webhook)
    call_ref TEXT,                 -- our own ref, injected as an agent variable (tool calls)
    name TEXT NOT NULL,
    phone TEXT,
    attempt_no INTEGER NOT NULL,
    started_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_call_ref ON pending(call_ref);
CREATE TABLE IF NOT EXISTS followup (
    name TEXT PRIMARY KEY,
    status TEXT NOT NULL,          -- scheduled / handoff / done
    next_date TEXT,                -- ISO date or NULL
    attempt_no INTEGER NOT NULL,
    flag TEXT,
    updated_at TEXT NOT NULL
);
"""


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


class Store:
    def __init__(self, path: str = "followup.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def schedule_state(self) -> dict:
        """{name: {"status","next_date","attempt_no"}} for build_call_list."""
        rows = self.db.execute(
            "SELECT name,status,next_date,attempt_no FROM followup").fetchall()
        return {r["name"]: {"status": r["status"], "next_date": _d(r["next_date"]),
                            "attempt_no": r["attempt_no"]} for r in rows}

    def mark_dispatched(self, attempt_id: str, name: str, phone: str, attempt_no: int,
                        today: date, call_ref: str | None = None) -> None:
        """Remember which client a dialled call belongs to, until its result lands."""
        self.db.execute(
            "INSERT OR REPLACE INTO pending(attempt_id,call_ref,name,phone,attempt_no,started_at)"
            " VALUES(?,?,?,?,?,?)",
            (attempt_id, call_ref, name, phone, attempt_no, today.isoformat()))
        self.db.commit()

    def take_pending(self, attempt_id: str = "", call_ref: str = "") -> dict | None:
        """Look up (and clear) a dispatched call. Matches on either id.

        The end-of-call webhook knows Sarvam's attempt_id; a mid-call tool knows
        only the call_ref we injected as an agent variable.
        """
        row = None
        if attempt_id:
            row = self.db.execute(
                "SELECT attempt_id,name,phone,attempt_no FROM pending WHERE attempt_id=?",
                (attempt_id,)).fetchone()
        if row is None and call_ref:
            row = self.db.execute(
                "SELECT attempt_id,name,phone,attempt_no FROM pending WHERE call_ref=?",
                (call_ref,)).fetchone()
        if row is None:
            return None
        self.db.execute("DELETE FROM pending WHERE attempt_id=?", (row["attempt_id"],))
        self.db.commit()
        return {"name": row["name"], "phone": row["phone"], "attempt_no": row["attempt_no"]}

    def record_outcome(self, name, phone, outcome, attempt_no, today: date,
                       promise_date: date | None = None, transcript: str | None = None
                       ) -> sched.NextAction:
        na = sched.next_action(outcome, today, promise_date, attempt_no)
        self.db.execute(
            "INSERT INTO calls(name,phone,attempt_at,attempt_no,outcome,promise_date,transcript)"
            " VALUES(?,?,?,?,?,?,?)",
            (name, phone, today.isoformat(), attempt_no, outcome,
             promise_date.isoformat() if promise_date else None, transcript))
        self.db.execute(
            "INSERT INTO followup(name,status,next_date,attempt_no,flag,updated_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET"
            " status=excluded.status, next_date=excluded.next_date,"
            " attempt_no=excluded.attempt_no, flag=excluded.flag, updated_at=excluded.updated_at",
            (name, na.status, na.next_date.isoformat() if na.next_date else None,
             attempt_no, na.flag, today.isoformat()))
        self.db.commit()
        return na

    def close(self):
        self.db.close()

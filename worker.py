"""Batch runner: dials a batch's queued attempts in priority order, in a background thread.

Right before each dial it re-checks the party (flags, cooldown, promises, attempt cap)
and the calling hours; anything that fails is skipped with the reason. It keeps at most
MAX_CONCURRENT_CALLS in flight, marks calls whose webhook never came as no_result,
and stops when the batch is cancelled. Nothing auto-resumes after an app restart.
"""
from __future__ import annotations
import logging
import shutil
import subprocess
import threading
import time
from datetime import datetime

import config
import db
import orchestrate
import relay_client
import schedule
import voice

log = logging.getLogger("worker")
POLL_SECONDS = 3
DIAL_GAP_SECONDS = 2

_threads: dict[int, threading.Thread] = {}
_lock = threading.Lock()


def start(batch_id: int, provider: voice.Provider) -> None:
    with _lock:
        t = _threads.get(batch_id)
        if t and t.is_alive():
            return
        t = threading.Thread(target=run, args=(batch_id, provider), name=f"batch-{batch_id}", daemon=True)
        _threads[batch_id] = t
        t.start()


def _keep_awake() -> subprocess.Popen | None:
    """On a Mac, stop idle sleep while a round runs (closing the lid still sleeps it)."""
    if shutil.which("caffeinate"):
        try:
            return subprocess.Popen(["caffeinate", "-i"])
        except OSError:
            pass
    return None


def run(batch_id: int, provider: voice.Provider, sleep=time.sleep, clock=datetime.now) -> None:
    conn = db.connect()
    awake = _keep_awake()
    try:
        while True:
            now = clock()
            db.expire_stale_dialing(conn, now)
            batch = db.get_batch(conn, batch_id)
            if batch is None or batch["status"] != "running":
                return                                    # cancelled; in-flight calls still finish
            test_number = batch["test_number"]
            att = db.next_queued(conn, batch_id)
            if att is None:
                if db.count_dialing(conn, batch_id) == 0:
                    db.finish_batch(conn, batch_id, "done", now)
                    return
                sleep(POLL_SECONDS)
                continue
            # test calls ring our own phone, so calling hours only guard real customers
            if not test_number and not schedule.within_calling_hours(now):
                db.skip_attempt(conn, att["id"], "outside_calling_hours", now)
                continue
            if db.count_dialing(conn) >= config.MAX_CONCURRENT_CALLS:
                sleep(POLL_SECONDS)
                continue
            reasons = db.reasons_for_party(conn, att["party_id"], now, ignore_attempt_id=att["id"])
            if reasons:
                db.skip_attempt(conn, att["id"], ",".join(reasons), now)
                continue
            # the balance is enforced here, not on the relay; re-checked before every real call
            if not test_number and ((b := relay_client.balance()) is None or b["balance"] <= 0):
                db.skip_attempt(conn, att["id"], "balance_used_up" if b else "balance_unknown", now)
                continue
            try:
                orchestrate.dispatch(conn, att, provider, test_number=test_number)
            except Exception as e:                        # attempt already marked failed
                log.warning("batch %s: attempt %s failed to dial: %s", batch_id, att["id"], e)
            sleep(DIAL_GAP_SECONDS)
    except Exception:
        log.exception("batch %s crashed", batch_id)
        db.finish_batch(conn, batch_id, "interrupted", clock())
    finally:
        conn.close()
        if awake:
            awake.terminate()

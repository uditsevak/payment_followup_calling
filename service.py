"""Receives Sarvam's end-of-call webhook and records the outcome.

Run:     python3 service.py      (always binds 8080, the port ngrok forwards to)
Expose:  ngrok http 8080  ->  SARVAM_WEBHOOK_URL=https://<ngrok-url>/webhook/sarvam

Every payload is also saved to data/webhooks/ for debugging.
"""
from __future__ import annotations
import json
from datetime import datetime, date
from pathlib import Path

from fastapi import FastAPI, Request

import orchestrate
import voice
from store import Store

app = FastAPI(title="Aura calling webhook")
HOOKS = Path("data/webhooks")
HOOKS.mkdir(parents=True, exist_ok=True)
DB = "followup.db"


@app.post("/webhook/sarvam")
async def sarvam_webhook(request: Request):
    payload = await request.json()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    (HOOKS / f"{stamp}.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    result = voice.parse_sarvam_webhook(payload)
    store = Store(DB)
    try:
        report = orchestrate.record_result(result, store, date.today())
    finally:
        store.close()

    if report is None:
        # not a call we dialled (or a duplicate) — raw payload is saved for inspection
        print(f"[webhook] UNMATCHED attempt_id={result.attempt_id!r} status={result.status} "
              f"disposition={result.disposition!r} (raw saved {stamp}.json)")
        return {"ok": True, "matched": False, "saved": f"{stamp}.json"}

    print(f"[webhook] {report.name}: {report.outcome} ({result.disposition or 'from transcript'})"
          f" -> next={report.next_date or report.next_status}"
          f"{'  ALERT' if report.alert else ''}  [{result.duration:.0f}s]")
    return {"ok": True, "matched": True, "client": report.name,
            "outcome": report.outcome, "alert": report.alert,
            "next": str(report.next_date or report.next_status), "saved": f"{stamp}.json"}


@app.get("/health")
def health():
    return {"ok": True, "webhooks_captured": len(list(HOOKS.glob("*.json")))}


@app.get("/webhooks/latest")
def latest():
    """The most recent raw payload, for debugging."""
    files = sorted(HOOKS.glob("*.json"))
    if not files:
        return {"error": "none captured yet"}
    return json.loads(files[-1].read_text())


if __name__ == "__main__":
    # plain `uvicorn` defaults to port 8000, which gives ngrok "502 Bad Gateway"
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)

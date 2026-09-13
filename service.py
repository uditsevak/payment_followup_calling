"""Public-facing service: receives Sarvam's call-result webhook.

Stage 1 (now): capture RAW payloads so we learn Sarvam's exact schema from one
real call, instead of guessing. Every payload is saved to data/webhooks/.
Stage 2 (once the shape is known): map it to a CallResult and feed orchestrate.

Run locally:   uvicorn service:app --port 8080
Expose it:     ngrok http 8080      -> put that https URL in Sarvam's webhook setting
"""
from __future__ import annotations
import json
from datetime import datetime, date, timedelta
from pathlib import Path

from fastapi import FastAPI, Request

import agent
import extract
import orchestrate
import voice
from store import Store

app = FastAPI(title="Aura calling webhook")
HOOKS = Path("data/webhooks")
HOOKS.mkdir(parents=True, exist_ok=True)
DB = "followup.db"

# Sarvam's field names are unknown until the first real call; try the likely ones.
_TRANSCRIPT_KEYS = ("transcript", "full_transcript", "conversation", "messages", "text")
_CALLID_KEYS = ("call_id", "callId", "id", "session_id")
_STATUS_KEYS = ("status", "call_status", "disposition", "outcome")
_VALID_OUTCOMES = set(agent.OUTCOME_TOOL["parameters"]["properties"]["outcome"]["enum"])


def _first(payload: dict, keys) -> object | None:
    for k in keys:
        if k in payload and payload[k]:
            return payload[k]
    return None


def _as_text(v) -> str:
    """Transcript may be a string or a list of {role, content} turns."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts = []
        for turn in v:
            if isinstance(turn, dict):
                parts.append(str(turn.get("content") or turn.get("text") or turn))
            else:
                parts.append(str(turn))
        return "\n".join(parts)
    return "" if v is None else str(v)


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
        # unknown attempt_id (or schema mismatch) — raw payload is saved for inspection
        print(f"[webhook] UNMATCHED attempt_id={result.attempt_id!r} status={result.status} "
              f"disposition={result.disposition!r} (raw saved {stamp}.json)")
        return {"ok": True, "matched": False, "saved": f"{stamp}.json"}

    print(f"[webhook] {report.name}: {report.outcome} ({result.disposition or 'from transcript'})"
          f" -> next={report.next_date or report.next_status}"
          f"{'  ALERT' if report.alert else ''}  [{result.duration:.0f}s]")
    return {"ok": True, "matched": True, "client": report.name,
            "outcome": report.outcome, "alert": report.alert,
            "next": str(report.next_date or report.next_status), "saved": f"{stamp}.json"}


@app.post("/tool/record_outcome")
async def record_outcome_tool(request: Request):
    """Endpoint for Sarvam's `record_outcome` tool, if tools are the HTTP kind.

    The agent's own disposition is more reliable than keyword-matching messy Hindi,
    so we prefer it — but transcript extraction stays the primary path, so this
    failing or never firing is harmless.
    """
    payload = await request.json()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    (HOOKS / f"tool_{stamp}.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    # tool args may be nested under a few likely keys
    args = payload
    for k in ("arguments", "args", "parameters", "input"):
        if isinstance(payload.get(k), dict):
            args = payload[k]
            break

    call_ref = str(args.get("call_ref") or payload.get("call_ref") or "")
    attempt_id = str(_first(payload, _CALLID_KEYS) or "")
    outcome = args.get("outcome")
    days = args.get("promise_in_days")
    print(f"[tool] ref={call_ref or '?'} attempt={attempt_id or '?'} outcome={outcome} "
          f"days={days} notes={args.get('notes')!r} (saved tool_{stamp}.json)")

    if not (call_ref or attempt_id) or outcome not in _VALID_OUTCOMES:
        # can't correlate or unrecognised — logged for inspection, transcript path still covers us
        return {"ok": True, "applied": False, "saved": f"tool_{stamp}.json"}

    store = Store(DB)
    try:
        p = store.take_pending(attempt_id=attempt_id, call_ref=call_ref)
        if p is None:
            return {"ok": True, "applied": False, "reason": "unknown attempt_id"}
        promise = (date.today() + timedelta(days=int(days))) if days else None
        na = store.record_outcome(p["name"], p["phone"], outcome, p["attempt_no"],
                                  date.today(), promise_date=promise,
                                  transcript=f"[tool] {args.get('notes','')}")
        print(f"[tool] {p['name']}: {outcome} -> next={na.next_date or na.status}")
        return {"ok": True, "applied": True, "client": p["name"], "outcome": outcome,
                "next": str(na.next_date or na.status)}
    finally:
        store.close()


@app.get("/health")
def health():
    return {"ok": True, "webhooks_captured": len(list(HOOKS.glob("*.json")))}


@app.get("/webhooks/latest")
def latest():
    """Inspect the most recent raw payload — use this to read Sarvam's schema."""
    files = sorted(HOOKS.glob("*.json"))
    if not files:
        return {"error": "none captured yet"}
    return json.loads(files[-1].read_text())

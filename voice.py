"""Sarvam: placing a call, and reading the end-of-call webhook.

Sarvam's outbound API is ASYNCHRONOUS: starting a call returns an `attempt_id`
and the transcript arrives later on a webhook. Only the relay (relay/app.py)
talks to Sarvam and holds the API key; the laptop app reaches Sarvam through
the relay (relay_client.py) and parses the webhook payloads the relay hands over.
"""
from __future__ import annotations
import os
from dataclasses import dataclass, field
from typing import Protocol

import requests


@dataclass
class CallRequest:
    to_number: str                  # the client we're calling
    variables: dict                 # orchestrate.call_variables() -> Sarvam agent_variables
    webhook_url: str = ""
    metadata: dict = field(default_factory=dict)   # echoed back on the webhook
    test_mode: bool = False         # test calls ring our own number and are never charged


@dataclass
class CallResult:
    """Built from the webhook, not from start_call."""
    answered: bool
    transcript: str = ""            # for display: Hindi where Sarvam gives it
    transcript_en: str = ""         # Sarvam's English rendering, for keyword fallback
    attempt_id: str = ""
    raw: dict = field(default_factory=dict)
    # Sarvam's agent reports its own structured result — more reliable than
    # keyword-matching the transcript, so we prefer these when present.
    disposition: str = ""        # e.g. "Promise to Pay"
    promise_raw: str = ""        # e.g. "3 days"
    summary: str = ""
    status: str = ""             # e.g. "connected"
    duration: float = 0.0
    metadata: dict = field(default_factory=dict)   # what we sent in webhook_config


def parse_sarvam_webhook(payload: dict) -> CallResult:
    """Map Sarvam's end-of-call payload. Field names confirmed from a real call."""
    turns = payload.get("interaction_transcript") or []
    lines, lines_en = [], []
    for t in turns:
        if not isinstance(t, dict):
            continue
        role = t.get("role", "?")
        if text := t.get("indic_text") or t.get("en_text") or "":
            lines.append(f"[{role}] {text}")
        if text_en := t.get("en_text") or "":
            lines_en.append(f"[{role}] {text_en}")
    transcript = "\n".join(lines)

    oav = payload.get("output_agent_variables") or payload.get("final_agent_variables") or {}
    status = str(payload.get("status") or "")
    # "connected" with real turns means a human actually spoke to the agent
    answered = bool(transcript.strip()) and status.lower() != "failed"

    return CallResult(
        answered=answered,
        transcript=transcript,
        transcript_en="\n".join(lines_en),
        attempt_id=str(payload.get("attempt_id") or ""),
        raw=payload,
        disposition=str(oav.get("call_disposition") or ""),
        promise_raw=str(oav.get("promise_to_pay_date") or ""),
        summary=str(oav.get("call_summary") or ""),
        status=status,
        duration=float(payload.get("duration") or 0.0),
        metadata=(payload.get("webhook_config") or {}).get("metadata") or {},
    )


class Provider(Protocol):
    def start_call(self, req: CallRequest) -> str: ...   # returns attempt_id


# --------------------------------------------------------------------------- real
@dataclass
class SarvamConfig:
    api_key: str
    org_id: str
    workspace_id: str
    app_id: str                      # the Sarvam agent ("app") id
    connection_id: str               # telephony connection
    agent_phone_number: str          # caller ID shown to the client
    app_version: int = 1
    language: str = "Hindi"
    # Confirmed from a live 422: the outbound API requires the X-API-Key header.
    auth_header: str = "X-API-Key"
    base: str = "https://apps.sarvam.ai"

    @classmethod
    def from_env(cls) -> "SarvamConfig":
        missing = [k for k in ("SARVAM_API_KEY", "SARVAM_ORG_ID", "SARVAM_WORKSPACE_ID",
                               "SARVAM_APP_ID", "SARVAM_CONNECTION_ID", "SARVAM_AGENT_PHONE")
                   if not os.getenv(k)]
        if missing:
            raise RuntimeError(f"missing env vars: {', '.join(missing)}")
        return cls(
            api_key=os.environ["SARVAM_API_KEY"],
            org_id=os.environ["SARVAM_ORG_ID"],
            workspace_id=os.environ["SARVAM_WORKSPACE_ID"],
            app_id=os.environ["SARVAM_APP_ID"],
            connection_id=os.environ["SARVAM_CONNECTION_ID"],
            agent_phone_number=os.environ["SARVAM_AGENT_PHONE"],
            app_version=int(os.getenv("SARVAM_APP_VERSION", "1")),
            auth_header=os.getenv("SARVAM_AUTH_HEADER", "X-API-Key"),
            base=os.getenv("SARVAM_BASE_URL", "https://apps.sarvam.ai").rstrip("/"),
        )


class SarvamProvider:
    """POST /api/outbounds/v1/orgs/{org}/workspaces/{ws}/outbounds -> {attempt_id}."""

    def __init__(self, cfg: SarvamConfig, timeout: int = 30):
        self.cfg = cfg
        self.timeout = timeout

    def _url(self) -> str:
        c = self.cfg
        return (f"{c.base}/api/outbounds/v1/orgs/{c.org_id}"
                f"/workspaces/{c.workspace_id}/outbounds")

    def payload(self, req: CallRequest) -> dict:
        """Built separately so it can be inspected/tested without dialling."""
        c = self.cfg
        app_config = {
            "app_id": c.app_id,
            "app_version": c.app_version,
            "app_type": "agent",
            "connection_config": {
                "connection_id": c.connection_id,
                "agent_phone_number": c.agent_phone_number,
            },
            "agent_variables": req.variables,
            "app_overrides": {"initial_language_name": c.language},
        }
        body = {"app_config": app_config,
                "user_config": {"user_phone_number": req.to_number}}
        if req.webhook_url:
            body["webhook_config"] = {"url": req.webhook_url, "metadata": req.metadata}
        return body

    def start_call(self, req: CallRequest) -> str:
        r = requests.post(self._url(), json=self.payload(req), timeout=self.timeout,
                          headers={"Content-Type": "application/json",
                                   self.cfg.auth_header: self.cfg.api_key})
        if not r.ok:
            # Sarvam returns 422 with a `detail` list naming the offending field —
            # surface it instead of a bare status code.
            raise RuntimeError(f"Sarvam {r.status_code} from {self._url()}\n{r.text[:1500]}")
        return r.json()["attempt_id"]

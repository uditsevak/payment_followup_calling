"""The Mac app's only link to the internet: the relay on Render (relay/app.py).

The relay holds the Sarvam key and the balance. Through it the app places calls,
collects finished-call results, and reads the balance. Configured by RELAY_URL and
RELAY_TOKEN in .env.
"""
from __future__ import annotations
import threading
import time

import requests

import config
import voice

TIMEOUT = 20
BALANCE_TTL_SECONDS = 30


class RelayError(RuntimeError):
    """The relay couldn't be reached or refused the request. The message is shown to staff."""


class BalanceUsedUp(RelayError):
    pass


def configured() -> bool:
    return bool(config.RELAY_URL and config.RELAY_TOKEN)


def _call(method: str, path: str, **kwargs) -> requests.Response:
    if not configured():
        raise RelayError("RELAY_URL and RELAY_TOKEN are not set in .env")
    try:
        r = requests.request(method, config.RELAY_URL + path, timeout=TIMEOUT,
                             headers={"Authorization": f"Bearer {config.RELAY_TOKEN}"}, **kwargs)
    except requests.RequestException as e:
        raise RelayError(f"can't reach the relay ({e.__class__.__name__}). Is the internet connected?") from e
    if r.status_code == 401:
        raise RelayError("the relay rejected this app's token (RELAY_TOKEN)")
    return r


def _message(r: requests.Response) -> str:
    try:
        return str(r.json().get("error") or r.text)[:500]
    except ValueError:
        return r.text[:500] or f"HTTP {r.status_code}"


class RelayProvider:
    """Places a call through the relay. Same interface the orchestrator expects."""

    def start_call(self, req: voice.CallRequest) -> str:
        r = _call("POST", "/v1/calls", json={"to_number": req.to_number, "variables": req.variables,
                                              "metadata": req.metadata, "test_mode": req.test_mode})
        if r.status_code == 402:
            raise BalanceUsedUp("balance used up")
        if not r.ok:
            raise RelayError(f"call not started: {_message(r)}")
        return r.json()["attempt_id"]


def problem(test_number: str = "") -> str | None:
    """Why calls can't be started right now, in words for staff; None if all is well."""
    try:
        r = _call("GET", "/v1/ping", params={"test_number": test_number} if test_number else None)
    except RelayError as e:
        return str(e)
    if not r.ok:
        return f"the relay isn't working: {_message(r)}"
    info = r.json()
    if info.get("sarvam_problem"):
        return f"the relay's Sarvam settings are incomplete: {info['sarvam_problem']}"
    if not info.get("webhook_ready"):
        return "the relay can't receive call results yet (PUBLIC_URL / WEBHOOK_SECRET)"
    if test_number and not info.get("test_number_allowed"):
        return f"{test_number} isn't registered on the relay as a test number (TEST_NUMBERS)"
    return None


# ---------------------------------------------------------------- balance
_cache: dict = {"at": 0.0, "value": None}
_lock = threading.Lock()


def balance(max_age: float = BALANCE_TTL_SECONDS) -> dict | None:
    """The balance from the relay, cached briefly. None if the relay can't be reached."""
    with _lock:
        if _cache["value"] is not None and time.monotonic() - _cache["at"] < max_age:
            return _cache["value"]
    try:
        r = _call("GET", "/v1/balance")
        value = r.json() if r.ok else None
    except (RelayError, ValueError):
        value = None
    if value is not None:
        value["low"] = value["balance"] < config.LOW_BALANCE
    with _lock:
        _cache.update(at=time.monotonic(), value=value)
    return value


def forget_balance() -> None:
    with _lock:
        _cache.update(at=0.0, value=None)


def billing() -> dict | None:
    try:
        r = _call("GET", "/v1/billing")
        return r.json() if r.ok else None
    except (RelayError, ValueError):
        return None


# ---------------------------------------------------------------- results
def fetch_results(call_refs: list[str], limit: int = 50) -> list[dict]:
    """Finished calls waiting on the relay, for these calls only: [{id, payload, cost}]."""
    if not call_refs:
        return []
    r = _call("GET", "/v1/results", params={"limit": limit, "refs": ",".join(call_refs[:500])})
    if not r.ok:
        raise RelayError(f"couldn't collect results: {_message(r)}")
    return r.json()["results"]


def ack(ids: list[int]) -> None:
    """Tell the relay these results are stored here, so it deletes its copy."""
    if ids:
        r = _call("POST", "/v1/results/ack", json={"ids": ids})
        if not r.ok:
            raise RelayError(f"couldn't confirm results: {_message(r)}")

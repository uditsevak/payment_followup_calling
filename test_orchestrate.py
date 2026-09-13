"""End-to-end self-check of the async calling loop with the mock provider.
Run: python3 test_orchestrate.py"""
import os, sys
if not os.path.exists("sample_outstanding.csv"):
    print("SKIP  needs the real Softcon export (gitignored, not in the repo)")
    sys.exit(0)

import os, tempfile
from datetime import date, timedelta
import orchestrate, voice, parse, agent
import schedule as s
from store import Store

T = date(2026, 9, 13)
CSV = "sample_outstanding.csv"


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def run(scenario, store=None, today=T):
    """dispatch -> simulate the webhook -> record. Mirrors the real async flow."""
    db = store or fresh_store()
    due = orchestrate.due_today(CSV, db, today)[0]
    p = voice.MockProvider(scenario)
    aid = orchestrate.dispatch_one(due, p, db, today, webhook_url="https://x/webhook/sarvam")
    return db, due, p.sent[-1], orchestrate.record_result(p.simulate_result(aid), db, today)


# --- the agent prompt carries the real per-client data + tone ---
due = orchestrate.due_today(CSV, fresh_store(), T)
assert len(due) == 56
top = max(due, key=lambda d: d.total_outst)          # the largest, most overdue debtor
r = agent.render(agent.context_from_due(top))
assert "Aura Clothing" in r["system_prompt"]
assert parse.inr(top.total_outst) in r["system_prompt"]   # Indian grouping: 3,12,951
assert "Serious" in r["system_prompt"]                # firmer tone for 769-day debt
assert str(top.bill_count) in r["system_prompt"]
v = r["variables"]
assert set(v) == set(agent.VARIABLES)
assert all(isinstance(x, str) and x for x in v.values())
assert "{{" not in r["system_prompt"] and "{{" not in r["first_message"]

# --- what actually goes on the wire to Sarvam ---
db, d0, sent, rep = run("promised_days")
assert sent.to_number.startswith("+91") and len(sent.to_number) == 13   # E.164
assert sent.variables["customer_name"] == d0.name.title()
assert sent.metadata["client_name"] == d0.name                          # webhook correlation
assert sent.webhook_url.endswith("/webhook/sarvam")

# --- a promise in days schedules the callback ---
assert rep.outcome == s.PROMISED and rep.next_status == s.SCHEDULED
assert rep.next_date == T + timedelta(days=6)        # "paanch din" (5) + 1 buffer
assert not rep.alert
assert d0.name not in {x.name for x in orchestrate.due_today(CSV, db, T)}

# --- a dispute parks the client and raises an alert ---
_, _, _, rep = run("dispute")
assert rep.outcome == s.DISPUTED and rep.next_status == s.HANDOFF and rep.alert

# --- no-answer retries tomorrow ---
_, _, _, rep = run("no_answer")
assert rep.outcome == s.NO_ANSWER and rep.next_date == T + timedelta(days=1)

# --- claims-paid ends the follow-up (next export confirms) ---
_, _, _, rep = run("paid")
assert rep.next_status == s.DONE

# --- an unknown/duplicate webhook is ignored safely, not crashed on ---
db = fresh_store()
assert orchestrate.record_result(
    voice.CallResult(answered=True, transcript="kuch bhi", attempt_id="never-seen"), db, T) is None

# --- batch dispatch tracks every call ---
db = fresh_store()
batch = orchestrate.due_today(CSV, db, T)[:5]
p = voice.MockProvider("promised_days")
ids = orchestrate.dispatch_batch(batch, p, db, T)
assert len(ids) == len(set(ids)) == 5
reps = [orchestrate.record_result(p.simulate_result(i), db, T) for i in ids]
assert all(r.next_status == s.SCHEDULED for r in reps)

# --- the Sarvam payload is shaped exactly as the API documents ---
cfg = voice.SarvamConfig(api_key="k", org_id="o", workspace_id="w", app_id="test-agent-id",
                         connection_id="c", agent_phone_number="+910000000000", app_version=3)
body = voice.SarvamProvider(cfg).payload(sent)
assert body["app_config"]["app_id"] == "test-agent-id"
assert body["app_config"]["app_version"] == 3
assert body["app_config"]["connection_config"]["agent_phone_number"] == "+910000000000"
assert body["app_config"]["agent_variables"]["customer_name"]
assert body["app_config"]["app_overrides"]["initial_language_name"] == "Hindi"
assert body["user_config"]["user_phone_number"].startswith("+91")
assert body["webhook_config"]["metadata"]["client_name"]

print("OK  async loop: dispatch -> webhook -> extract -> store -> next action")

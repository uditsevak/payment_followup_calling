# Aura Clothing — Hindi payment-reminder voice agent

Reads the weekly Softcon "Outstanding Payment Details" export, works out who is due a
reminder, calls them through a Sarvam voice agent (Hindi, English numbers), and schedules
the follow-up from what the customer said.

## Files

| File | Role |
|---|---|
| `parse.py` | Softcon CSV export -> per-client dues; callable (mobile) vs manual follow-up |
| `schedule.py` | Follow-up rules (promise / no date / no answer / dispute) + today's call list |
| `store.py` | SQLite state (`followup.db`): dialled calls, attempts, promises, transcripts |
| `agent.py` | Canonical agent prompt + per-call variables (`python3 agent.py` prints it) |
| `voice.py` | Sarvam outbound-call API + webhook payload parsing |
| `extract.py` | Agent disposition / transcript -> outcome + promise date |
| `orchestrate.py` | Dispatch calls; record results when the webhook lands |
| `service.py` | Webhook receiver (`POST /webhook/sarvam`) |
| `dial.py` | Place one controlled call (dry run by default) |

Never committed (see `.gitignore`): `.env`, the Softcon CSV exports, `followup.db`, `data/`.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # fill in every value
```

Put the Softcon export in the project folder (default name `sample_outstanding.csv`,
or pass `--csv`).

## Running

Two terminals, both left running:

```bash
python3 service.py        # webhook receiver on port 8080
ngrok http 8080           # copy the https URL
```

Set in `.env` (the ngrok URL changes every restart on the free plan):

```
SARVAM_WEBHOOK_URL=https://<this-laptop's-ngrok-url>/webhook/sarvam
```

`.env` is per machine. Never copy another laptop's `SARVAM_WEBHOOK_URL` — results would go
to that machine.

Place a call:

```bash
python3 dial.py +91XXXXXXXXXX --client DIVINE           # dry run: payload + webhook check
python3 dial.py +91XXXXXXXXXX --client DIVINE --live    # dials
```

`dial.py` refuses `--live` unless the webhook check prints `OK`.

## Sarvam agent configuration

- Variables (exactly these five): `customer_name`, `outstanding_amount`, `bill_count`,
  `oldest_days`, `tone_instruction`
- Output variables read from the webhook: `call_disposition`, `promise_to_pay_date`,
  `call_summary`
- No tools. Do not add `call_ref` as a variable (Sarvam rejects undeclared variables;
  correlation uses webhook metadata).
- Prompt: `python3 agent.py` prints the paste-ready greeting + instructions.
- After editing the agent, publish it and set `SARVAM_APP_VERSION` to the new version.

## Troubleshooting: call came, no result

On the laptop that placed the call:

1. Did `dial.py` print `webhook check : OK`? If not, it names the problem.
2. ngrok shows `502 Bad Gateway` -> `service.py` isn't running on 8080.
3. Nothing in the `service.py` terminal -> Sarvam posted elsewhere: stale ngrok URL or a
   copied `.env`.
4. `[webhook] UNMATCHED` -> the call was dialled with a different `followup.db`.
   `curl localhost:8080/webhooks/latest` shows the payload.
5. Lost a result? ngrok keeps it: open http://127.0.0.1:4040, select the
   `POST /webhook/sarvam` request, press **Replay** once `service.py` is running.

# Sarvam wiring — routes, cURL, and setup order

## 1. Start the service and expose it

```bash
uvicorn service:app --port 8080      # terminal 1
ngrok http 8080                      # terminal 2 -> copy the https URL
```

Everything below uses that ngrok URL. Call it `$NGROK`, e.g.
`https://abc123.ngrok-free.app`. It changes every time you restart ngrok on the
free plan, so re-paste it into both places when it does.

## 2. The two routes Sarvam needs

| Route | Method | What it's for | Where to put it in Sarvam |
|---|---|---|---|
| `/webhook/sarvam` | POST | End-of-call result + transcript | `.env` -> `SARVAM_WEBHOOK_URL` (we send it per call) |
| `/tool/record_outcome` | POST | The `record_outcome` tool | The tool's cURL (below) |

Useful for debugging (open in a browser):

| Route | What it shows |
|---|---|
| `GET /health` | service is up + how many payloads captured |
| `GET /webhooks/latest` | the most recent raw payload — use this to read Sarvam's schema |

## 3. cURL for the `record_outcome` tool

Paste this into Sarvam's "Set up the API call" box, replacing `$NGROK`:

```bash
curl -X POST https://$NGROK/tool/record_outcome \
  -H 'Content-Type: application/json' \
  -H 'ngrok-skip-browser-warning: true' \
  -d '{"call_ref":"{{call_ref}}","outcome":"promised","promise_in_days":7,"notes":"short note for the team"}'
```

After it fills in method/URL/headers/body, configure the **parameters** the agent
fills at runtime:

- `outcome` — string, **required**, one of:
  `promised`, `reached_no_date`, `claims_paid`, `disputed`, `wants_human`,
  `wrong_number`, `refused`
- `promise_in_days` — integer, optional: days until payment, if the customer gave one
- `notes` — string, optional: one short line for the Aura Clothing team

**Leave `call_ref` as the literal `{{call_ref}}` template.** It is NOT a parameter the
agent fills — it is an agent variable we inject on every call so the tool can be
matched back to the right client. The values `"promised"` / `7` / `"short note..."`
in the cURL are just examples for Sarvam's parser; the agent overwrites them.

## 4. Variables to configure on the agent

From the prompt (conversation content):
`customer_name`, `outstanding_amount`, `bill_count`, `oldest_days`, `tone_instruction`

Plus one system variable used only by the tool:
`call_ref`

All six are sent in `agent_variables` on every outbound call.

## 5. Order of operations for the first live call

1. Paste `sarvam-agent-prompt.txt` into the agent; add the 6 variables.
2. Create the `record_outcome` tool with the cURL above.
3. Fill `.env` (see `.env.example`), including `SARVAM_WEBHOOK_URL=https://$NGROK/webhook/sarvam`.
4. `python3 dial.py +91YOURNUMBER --client DIVINE` — dry run, check the payload.
5. Add `--live`. Your phone rings.
6. `curl localhost:8080/webhooks/latest` and send me the output.

## If the tool doesn't correlate

If `{{call_ref}}` isn't substituted by Sarvam inside tool bodies, the endpoint
returns `applied: false` and saves the payload to `data/webhooks/tool_*.json`
instead of guessing. Send me one and I'll match on whatever id Sarvam does send.
Transcript extraction stays the primary path either way, so nothing breaks.

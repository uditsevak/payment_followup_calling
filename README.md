# Aura Clothing — payment follow-up calls

Staff upload each salesperson's weekly Softcon "Outstanding Payment Details" export. The
dashboard works out who is genuinely overdue and worth a call, ranks them, and a Sarvam voice
agent calls the ones staff select, in Hindi. Each call's result (transcript, outcome, promise)
comes back to that party's page.

## Files

| File | Role |
|---|---|
| `app.py` | The dashboard and the Sarvam webhook, one FastAPI app (`python3 app.py`) |
| `templates/`, `static/` | Dashboard pages, styles, and the small amount of JavaScript |
| `parse.py` | Reads the Softcon CSV: parties, phones, bills, export date, subtotal checks |
| `snapshot.py` | Per-party rollup for one upload: collectable amount, age bucket, priority, exclusions |
| `config.py` | Every threshold, each overridable from `.env` |
| `db.py` | SQLite (`aura.db`): uploads as snapshots, parties, calls, promises, calling rounds |
| `schedule.py` | Call outcomes, and whether a party can be called right now |
| `history.py` | Briefing on earlier calls that the agent gets before each call |
| `spoken.py` | Figures as spoken English words (Indian numbering), overdue time as months/years |
| `voice.py` | Sarvam outbound-call API and webhook parsing |
| `extract.py` | Turns Sarvam's disposition or the transcript into an outcome and promise date |
| `orchestrate.py` | Builds the variables sent to Sarvam, starts one call, records its result |
| `worker.py` | Runs a calling round in the background |
| `topup.py` | Records money added to the calling balance; shows the balance |
| `dial.py` | Debugging: place one party's call to your own number |
| `check_parser.py` | Regression check of the parser against the reference export |

Never committed (see `.gitignore`): `.env`, Softcon exports, `aura.db`, `data/`.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in every value
```

Set `DASHBOARD_PASSWORD`, and set `SESSION_SECRET` to the output of
`python3 -c "import secrets; print(secrets.token_hex(32))"`.

## Running

Two terminals, both left running:

```bash
python3 app.py      # dashboard + webhook on port 8080
ngrok http 8080     # copy the https URL
```

Put that URL in `.env` as `SARVAM_WEBHOOK_URL=https://<ngrok-url>/webhook/sarvam`, then restart
`app.py`. The app reads `.env` only when it starts, and the free ngrok URL changes every time
ngrok restarts.

Open http://127.0.0.1:8080 (or the ngrok URL) and log in.

## Test mode: start here

With `TEST_DIAL_NUMBER=+91XXXXXXXXXX` in `.env`, every call rings that number instead of the
customer, using the customer's real figures in the conversation. Every page shows a red banner.
Test calls never create real promises or holds, and never count toward a party's cooldown or
attempt limit.

Remove `TEST_DIAL_NUMBER` and restart only when you mean to call real customers.

## Using the dashboard

1. **Uploads**: upload the export. You get the totals, any lines that didn't add up, and what
   changed since that salesperson's previous upload.
2. **Call queue**: "Ready to call" is ranked. Tick parties, then **Review calls**, then
   **Call N parties**. At most 30 per round.
3. **Calling round**: updates live. **Stop remaining calls** stops the ones not yet dialled.
4. **Calls**: every call with its summary, result, length and cost. Filter by dates, party, result,
   salesperson, and real or test calls; the totals follow the filter.
5. **Balance** (top bar): money left for calls. It turns red below ₹500 and new calls stop at ₹0.
6. **Party page**: the account, bills, every call with its transcript (Hindi or English),
   promises, and calling controls (do not call, on hold, disputed, snooze, phone numbers, notes).

## How the numbers are worked out

- A blank `Due` means the bill is still inside its 90-day credit period. It is never chased.
- The agent asks for the **collectable** amount: `min(overdue, net)`, so returns are always netted.
- The agent speaks Hindi, but says figures in English words with Indian numbering: the exact
  collectable amount, never rounded (₹95,550 is "ninety five thousand five hundred fifty rupees"),
  and how long it's been overdue in months or years rather than days (155 days is "five months").
  See `spoken.py`.
- Age buckets use the oldest overdue bill: 1–30 days (reminder tone), 31–90 (firm),
  91–365 (escalated), over a year (final).
- Priority is `collectable × age weight`. The weight uses rupee-weighted days overdue, capped at
  500 days and reduced past two years, when recovery gets unlikely.
- A party is **not called** when any of these apply: no phone; landline only; nothing overdue;
  we owe them money; under ₹2,000 collectable; over ₹1,00,000 (the owner calls); do not call,
  on hold or disputed; snoozed; a call already queued or ringing; called in the last 3 days;
  gave no date in the last 7 days; a promised date not reached yet; 3 attempts in 14 days;
  outside 9am–9pm.
- After a call: a promise is recorded against its date. A dispute sets **Disputed**. Wanting a
  person, a wrong number, a refusal or "already paid" sets **On hold**. Someone who says they already paid is asked to send their ledger
  to their salesperson (from the export's "Agent Name" line); the hold note tells staff to check it. Staff clear these on the
  party page.
- Each upload is a snapshot. Parties, calls, promises, flags, notes and numbers staff added carry
  over; balances and everything computed from them are recalculated. On upload, open promises are
  settled: **kept** if nothing collectable is left or the party dropped out of the export,
  **broken** if the date passed and money is still owed. Uploads are separate per salesperson.
- Before each call the agent gets a briefing on the last 90 days of calls to that party: when we
  first called, what they said last time, whether a promised date has passed, and how many promises
  were missed. It recalls this in one sentence and gets firmer when promises keep slipping. Each
  call on the party page shows the briefing the agent had.
- All thresholds live in `config.py` and can be overridden in `.env`.

Check the parser against the reference export after any change to `parse.py` or `snapshot.py`:

```bash
python3 check_parser.py
```

## Sarvam agent configuration

- The prompt and the greeting live only in Sarvam. Edit them there, publish, and set
  `SARVAM_APP_VERSION` to the new version. Our code only sends the variables below
  (`orchestrate.call_variables`).
- Variables on the agent, exactly these seven: `customer_name`, `outstanding_amount`, `bill_count`,
  `oldest_days`, `tone_instruction`, `call_history`, `salesperson_name`. A variable missing on the agent makes every call fail with
  "not found in agent variables".
- Output variables read from the webhook: `call_disposition`, `promise_to_pay_date`, `call_summary`.
- No tools. Don't add `call_ref` as a variable; calls are matched through webhook metadata.

## Balance and call costs

Calls cost ₹4.5 per minute, counted per started minute: a 67-second call is 2 minutes, ₹9. Calls
with no talk time cost nothing, and test-mode calls are shown but never charged. Each call's cost is
fixed when it ends, so changing `COST_PER_MINUTE` in `.env` never reprices old calls.

Money is added only from the command line, on the machine where the app runs, so the customer
can't top themselves up:

```bash
python3 topup.py                         # balance and history
python3 topup.py 5000 "UPI ref 41234"    # add Rs 5,000
python3 topup.py -250 "entered twice"    # a negative amount corrects a mistake
```

At ₹0 the dashboard won't start new calls, and a running round skips the rest ("Balance used up").
Calls already ringing still finish.

## One call from the command line

```bash
python3 dial.py --list
python3 dial.py "PARTY NAME" --to +91XXXXXXXXXX          # dry run: payload + webhook check
python3 dial.py "PARTY NAME" --to +91XXXXXXXXXX --live   # rings --to, recorded as a test call
```

## Troubleshooting

- **"Not started. Call results can't reach the dashboard"**: the message names the cause. Usually
  ngrok restarted (new URL) or `app.py` isn't running behind it.
- **ngrok shows `502 Bad Gateway`**: `app.py` isn't running on port 8080.
- **A call shows "No result"**: no webhook arrived within 15 minutes. ngrok keeps the request: open
  http://127.0.0.1:4040, select `POST /webhook/sarvam`, press **Replay**. Late results are still
  recorded.
- **Everyone is logged out after a restart**: set `SESSION_SECRET` in `.env`.
- **A change to `.env` had no effect**: restart `app.py`.

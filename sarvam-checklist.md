# What to confirm & collect from Sarvam (or whichever provider)

Bring these back and I can implement `voice.py` (`SarvamProvider`) directly.
The **must-haves** are dealbreakers — if any is "no", we need a different provider
or a telephony add-on (Exotel/Plivo/Twilio) underneath.

## Must-haves (dealbreakers)
1. **Outbound PSTN calls** — can it *dial an Indian mobile* itself, or does it only
   do the voice/AI and need a telephony provider (Exotel/Plivo/Twilio) bolted on?
   → If it needs one, which, and does Sarvam integrate with it out of the box?
   ANS : yes it does dial indian numbers
2. **Hindi voice agent** — real-time speech-to-text + text-to-speech in Hindi, and can it
   speak **numbers/dates in English** while talking Hindi? (test a sample if possible)
   ANS : Yes it can speak numbers but it is a bit weak at understanding dates. If someone says they will pay by 14th september its a bit weak at that

3. **Start a call via API** — the HTTP endpoint to trigger one outbound call, the
   **auth** (API key?), and the request body shape.
   ANS : I have put the API in the env

4. **Transcript returned** — do we get the full call transcript? **Synchronously** in the
   API response, or **later via a webhook**? (This decides sync vs async in our adapter.)
   ANS : It does get a transcript 

5. **Caller ID** — can it present **+91 83569 47553** as the number the client sees?
   What verification/KYC do they need to allow that?
   ANS : Yes

## Important
6. **Per-call dynamic variables** — can we inject this client's name / total / bill count /
   tone into the agent prompt at call time? (We build these in `agent.py`.)
   ANS : Yes

7. **No-answer / voicemail** — does it detect no-pickup / answering machine, and can it
   **play a voicemail message**?
   ANS : Yes

8. **Pricing** — per-minute cost, any monthly minimum, and max concurrent calls allowed.
ANS : We tested with one call because I had free credits. So it went on for 67 seconds and it costed us 9 rs as usage cost and 0.8 as telephony cost

## Nice-to-have
9. **End-of-call function/tool calling** — can the agent emit a structured outcome
   (we already extract from the transcript, so this is a bonus, not required).
   Ans : Dont know
10. **Compliance** — any DLT / caller-ID registration they require for automated voice;
    how they handle the "call may be recorded" disclosure.
    Ans : Havent tested

## The exact values I need to plug in
- API key (and base URL / region if any)
- Call-create **endpoint** + a sample request body
- If async: the **webhook** URL setting + a sample webhook payload (so I can parse it)
- Any **agent/assistant ID** if they require you to pre-create an agent in their dashboard
- The voice ID/name you pick for the Hindi female voice

## How each answer lands in the code
- Sync transcript → `SarvamProvider.place_call()` returns the `CallResult` directly.
- Async webhook → `place_call()` just starts the call; a small webhook handler builds the
  `CallResult` when Sarvam posts back (I'll add that in the service layer, P3).
- Needs a telephony provider underneath → same `voice.py` seam, we just call that provider
  for dialing and Sarvam for the voice — still one file, nothing else changes.

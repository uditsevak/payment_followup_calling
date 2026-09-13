# Questions for the Hindi Payment-Reminder Voice Agent

Answers I need before I can build. **Sections 1 & 2 are the priority — start there.**
Nothing else can be designed until we know what the CRM can do.

---

## 1. The CRM (answer this first)

- What is it? Product name + version, or custom-built? Who maintains it?
- Where does it run — one office PC, a local server, cloud? Reachable over internet or LAN-only?
- What database is behind it (MySQL, SQL Server, Access, etc.)? Can we get read access?
- Does it have an API or webhooks? Any docs? Any existing integrations (Tally, WhatsApp, SMS)?
- Can we write data back into it, or read-only?
- Who can grant access — vendor, internal IT, or you?
- If none of the above: can it export a daily CSV/Excel of outstanding invoices?

## 2. Data the CRM must give per client

Confirm each field exists and is kept up to date:

- Client name + does the person speak Hindi
- Mobile number (the decision-maker's, not office reception)
- Invoice / order number
- Amount outstanding (and original amount if partial payments happen)
- Delivery date and payment due date
- Payment status (unpaid / partial / paid) — how fresh is it?
- Any prior follow-up notes
- A unique ID per client/invoice

## 3. When to call

- Exact rules — how many days before due, on due date, how often when overdue?
- Allowed calling hours (legal window is ~9am–9pm).
- Max attempts per client and minimum gap between calls.
- How fast does "paid" show up in the CRM so we stop calling?

## 4. What the agent says

- Goal of the call — just a reminder, get a promise-to-pay date, offer a payment link?
- Tone (formal/friendly), how to address clients, company name to state.
- How to confirm it's the right person before discussing money.
- Outcomes to record: will pay by <date>, already paid, disputes amount, wants a human, wrong number, refuses, callback.
- When a client wants a human — transfer the call, or log it and notify staff? Whose number?
- What the agent must never do (no discounts, no threats).
- Leave a voicemail or not?

## 5. Retries

- What to do on no-answer / busy / dropped — how many retries and how spaced?
- When to give up on a number and flag it for a human?

## 6. After the call

- Where do results go — back into the CRM, or a separate sheet/dashboard?
- Should we send a UPI link / bank details / reminder by SMS or WhatsApp? Which channel, which account?
- Staff notifications — daily summary? Instant alert on disputes? To whom, via what?
- Record calls and store them? For how long?

## 7. Legal / compliance (India)

- How do you currently handle DND numbers and TRAI rules for outbound calls? (May need DLT registration.)
- OK to play a "this call may be recorded" disclosure?
- Do clients agree to phone follow-up at time of sale? (These are existing customers, correct?)

## 8. Phone number

- What caller number should show up — a dedicated business line, or should we get one?
- Any existing phone system to reuse?
- Outbound only, or should the number also handle clients calling back?

## 9. Language

- Hindi confirmed — but do clients mix in English (numbers, dates, amounts)?
- Any regional languages/dialects in the client base?
- Voice preference (male/female, formal). Any names/brands the agent must pronounce correctly.

## 10. Budget & ownership

- Rough budget — acceptable cost per call and monthly ceiling.
- Who owns this after launch — who updates the script and watches for failures?
- What does "working" mean to you (clients reached, promises collected, time saved)?
- If the system is down for a day, is it fine to just retry the next cycle?

## 11. To decide together

- Fully automatic (calls on its own) vs. staff approve the daily call list first?
- Start with a small pilot group of clients before going live on everyone?

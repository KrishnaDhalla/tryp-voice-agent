# Tryp Voice Support — Architecture & Build Plan

A 24/7 voice support agent for tryp.com. A traveller speaks; the bot identifies the issue, verifies them, looks up their booking, resolves the safe stuff instantly, and cleanly escalates anything risky to a human with a ready-made summary.

> Build spec for Claude Code. Optimised for a small, reliable, fully-free demo built under time pressure. When in doubt, cut scope and escalate rather than guess.

---

## 1. The product in one example

> **User:** "Hi, my flight got moved and I don't know what to do — my reference is TRYP-A1B2C3."
> **Bot:** "I can help. To pull up the booking, can you confirm the last name on it?" → *(identity check)*
> **Bot:** "Thanks. I see your Kolkata–Bali trip, departing 14 May. I've just re-sent your full itinerary to the email on file." *(instant, safe action)*
> **User:** "I actually need to move it to the 18th."
> **Bot:** "Date changes are handled by a specialist so we get your fare rules right. I've logged the request — moving TRYP-A1B2C3 from 14 to 18 May — and a human agent will pick this up with everything already in front of them. You'll get a reply shortly." *(detect → summarise → escalate)*

The demo's best moment is **not** the resolution — it's the bot recognising a case it shouldn't touch and handing it off cleanly. That is what reads as mature engineering.

---

## 2. The one rule that governs everything

A support bot that is **confidently wrong** is worse than no bot. So:

> The bot may only **act** on operations that are **safe, reversible, and low-stakes**: look up a booking (after identity check), re-send an itinerary, explain a written policy. The moment something **touches money, changes booking state, or is ambiguous**, it **explains what it sees and escalates** — it never guesses, and never processes a refund or a change itself.

Escalation is a **feature, not a fallback.** Frame it that way in the demo.

---

## 3. Scope (kept deliberately tight)

**Build for real (4 flows):**
- **Booking lookup** — the spine; everything depends on it. Includes a lightweight identity check.
- **Resend itinerary** — the cleanest "it just *did* something" instant win (mocked send).
- **Policy / refund explanation** — grounded in stored policy text; eligibility decided by rules, not the LLM.
- **Human handoff with auto-generated summary** — the escalation showcase.

**Detect → summarise → escalate (do NOT fully resolve):**
- **Date-change** intent.
- **Complaint** / dissatisfaction.

**Explicitly out (mention as roadmap, do not build):** real bookings, real payments/refund *processing*, real email sending, login/auth, the Playwright scraper, a vector database, multilingual, streaming STT, telephony.

---

## 4. Tech stack (mostly reused from the prior plan)

| Layer | Choice | Notes | Cost |
|---|---|---|---|
| Frontend | React + Vite + TS | One screen: Talk button, transcript, booking card, escalation panel | Free |
| Backend API | Python + FastAPI | Hides keys; runs the rules engine; Python = job-fit | Free (local) |
| Speech-to-Text | Groq Whisper (`whisper-large-v3-turbo`) | Free tier; portable across web/app | Free |
| Reasoning / orchestrator | Gemini Flash (Google AI Studio) | Intent, entity extraction, tool calls, escalation decision | Free |
| Text-to-Speech | Browser `speechSynthesis` (web MVP) | Behind a one-function wrapper; swap for an API later | Free |
| Database | Supabase (Postgres) | Mock customers, bookings, policies, escalations | Free |
| Rules engine | Plain Python module | Deterministic; decides refund eligibility, cancel windows | Free |

No scraper in the MVP. (Optional later: ingest tryp's own public help-centre pages — legitimate, their content — into a knowledge base for RAG.)

---

## 5. The three "brains" — keep their jobs separate

This separation is the core sophistication; draw it out in the interview.

| Concern | Owner | Why |
|---|---|---|
| Hear, extract intent + booking ref, summarise complaint, **decide when to escalate**, speak the reply | **LLM (Gemini)** | Language and judgment about *routing*, not about money |
| Refund eligibility, refund amount, cancellation window, what a fare type allows | **Deterministic rules (Python)** | Money/state decisions must be exact and auditable — never an LLM guess |
| The *wording* of policy explanations | **Stored policy text (RAG-lite)** | Grounds the spoken answer so it can't invent a policy |

> **RAG note:** for a handful of policy paragraphs, "RAG" = load the relevant policy text into the prompt via the `get_policy` tool. A vector DB (`pgvector` in Supabase) is the correct answer only when the knowledge base is large — **describe** it as the scale path; do not build it now.

The hard line: **the LLM never computes a refund.** It calls `check_refund_eligibility`, the rules engine returns a verdict, and the LLM only *explains* that verdict aloud.

---

## 6. System architecture

```mermaid
flowchart TD
    subgraph Client["React Frontend"]
        Mic["🎤 Talk (record)"]
        Player["🔊 speechSynthesis"]
        UI["Transcript · Booking card · Escalation panel"]
    end

    subgraph Backend["Python FastAPI (local)"]
        VT["/voice-turn"]
        STT["stt.py → Groq Whisper"]
        Brain["brain.py → Gemini Flash + tools"]
        Rules["policy_engine.py<br/>(deterministic rules)"]
        Tools["tools.py → booking / itinerary / policy / escalate"]
    end

    subgraph Data["Supabase (Postgres)"]
        Cust[("customers (+ risk_flag)")]
        Book[("bookings")]
        Pol[("policies")]
        Esc[("escalations")]
        Msg[("conversations / messages")]
    end

    Mic -->|audio| VT --> STT --> Brain
    Brain -->|tool calls| Tools
    Tools --> Book
    Tools --> Cust
    Tools --> Pol
    Tools --> Esc
    Tools --> Rules
    Brain -->|reply text + UI data| VT -->|JSON| UI
    VT -->|reply text| Player
    Brain --> Msg
```

---

## 7. Escalation decision logic

```mermaid
flowchart TD
    A[Transcribe + identify intent] --> B{Transcription clear<br/>and intent parsed?}
    B -- no --> E[ESCALATE]
    B -- yes --> C{Identity verified?}
    C -- no --> C2[Ask once for last name/email] --> C3{Verified now?}
    C3 -- no --> E
    C3 -- yes --> D
    C -- yes --> D{Customer/booking<br/>risk_flag set?}
    D -- yes --> E
    D -- no --> F{Intent type}
    F -- lookup / resend / explain policy --> G[Handle automatically<br/>safe + reversible]
    F -- refund: user wants it PROCESSED --> E
    F -- date change / rebooking --> E
    F -- complaint / anger / asks for human --> E
    G --> H["Anything else?"]
    E --> I[Create escalation record<br/>with auto-summary + transcript]
```

**Hard escalation triggers (any one fires):** unclear transcription or intent; identity not verified; `risk_flag` set; any request to *process* money or *change* booking state; explicit request for a human; detected complaint/anger.

---

## 8. One turn, end to end

```mermaid
sequenceDiagram
    participant U as User
    participant R as React
    participant F as FastAPI
    participant G as Groq Whisper
    participant M as Gemini Flash
    participant P as Rules engine
    participant D as Supabase

    U->>R: speaks (press & hold)
    R->>F: POST /voice-turn (audio + session_id)
    F->>G: transcribe(audio)
    G-->>F: transcript
    F->>M: messages + tools
    M->>F: tool_call verify_and_lookup_booking(ref, last_name)
    F->>D: fetch booking + customer
    D-->>F: row (incl. risk_flag, fare_type)
    F-->>M: result
    alt safe request (resend / explain)
        M->>F: tool_call resend_itinerary / get_policy
        F->>P: (if refund) check_refund_eligibility
        P-->>F: deterministic verdict
        F-->>M: result
        M-->>F: spoken reply
    else risky / ambiguous
        M->>F: tool_call escalate_to_human(summary)
        F->>D: insert escalation
        M-->>F: "I've handed this to an agent…"
    end
    F-->>R: { transcript, reply_text, booking?, escalation? }
    R->>U: speaks reply + updates UI
```

---

## 9. The brain's tools (function-calling contracts)

```text
verify_and_lookup_booking(booking_ref?, email?, last_name)
  → { found, identity_ok, booking?, customer_risk_flag }
  Identity passes only if last_name matches the record. If risk_flag is true,
  return the booking summary but mark must_escalate = true.

resend_itinerary(booking_ref)
  → { sent: true }   # mocked: marks/logs a send. Safe, reversible.

get_policy(topic, fare_type)            # topic: cancellation | refund | date_change
  → { policy_text, structured_rules }   # text grounds the spoken explanation

check_refund_eligibility(booking_ref)   # DETERMINISTIC — rules engine, not LLM
  → { eligible, refund_percent, refund_amount, reason }
  The LLM explains this verdict; it must never compute the number itself.

escalate_to_human(booking_ref?, issue_type, summary)
  → { ticket_id }   # inserts an escalation row with summary + transcript
```

---

## 10. Database schema (Supabase / Postgres)

```sql
create table customers (
  id          bigint generated always as identity primary key,
  full_name   text not null,
  last_name   text not null,         -- used for the identity check
  email       text not null,
  phone       text,
  risk_flag   boolean default false, -- fraud/abuse marker → forces escalation
  risk_reason text,
  created_at  timestamptz default now()
);

create table bookings (
  id          bigint generated always as identity primary key,
  booking_ref text unique not null,  -- e.g. TRYP-A1B2C3
  customer_id bigint references customers(id),
  status      text default 'confirmed',  -- confirmed | cancelled | completed
  origin      text,
  destination text,
  segments    jsonb,                 -- multi-leg itinerary (virtual interlining)
  depart_date date,
  return_date date,
  fare_type   text,                  -- refundable | partial | non_refundable
  total_price numeric,
  currency    text default 'INR',
  created_at  timestamptz default now()
);

create table policies (
  id               bigint generated always as identity primary key,
  topic            text,             -- cancellation | refund | date_change
  fare_type        text,             -- refundable | partial | non_refundable
  refundable       boolean,
  cancel_window_hr int,              -- free-cancel window before departure
  refund_percent   int,
  change_allowed   boolean,
  change_fee       numeric,
  policy_text      text              -- human-readable, grounds the explanation
);

create table escalations (
  id          bigint generated always as identity primary key,
  ticket_id   text unique,
  booking_ref text,
  session_id  text,
  issue_type  text,                  -- date_change | refund | complaint | other
  summary     text,                  -- auto-generated for the human agent
  transcript  text,
  status      text default 'open',
  created_at  timestamptz default now()
);

create table conversations (
  id         uuid primary key default gen_random_uuid(),
  session_id text not null,
  created_at timestamptz default now()
);

create table messages (
  id              bigint generated always as identity primary key,
  conversation_id uuid references conversations(id),
  role            text check (role in ('user','assistant')),
  content         text,
  created_at      timestamptz default now()
);
```

Seed ~5 customers (one with `risk_flag = true`), ~8 bookings across fare types, and a small `policies` matrix.

---

## 11. Identity verification (don't skip naming it)

Pulling booking details exposes PII, so the bot verifies before revealing anything: it asks for the **last name** (or email) and matches it against the record before reading out details. For the mock this is a simple field match — but **say in the demo** that production would use proper verification (OTP, account auth). It shows you see the privacy surface, which the security review will flag anyway.

---

## 12. Project structure

```
tryp-voice-support/
├── frontend/                 # React + Vite + TS
│   └── src/
│       ├── App.tsx
│       ├── components/{TalkButton,Transcript,BookingCard,EscalationPanel}.tsx
│       └── lib/{audio,api,tts}.ts
├── backend/                  # Python + FastAPI
│   ├── main.py               # /voice-turn, /chat, /health
│   ├── stt.py                # Groq Whisper
│   ├── brain.py              # Gemini Flash + tool definitions + escalation policy
│   ├── tools.py              # the 5 tools in §9
│   ├── policy_engine.py      # DETERMINISTIC rules (eligibility, windows)
│   ├── db.py                 # Supabase client
│   └── requirements.txt
├── seed/seed_data.sql        # mock customers, bookings, policies
├── .env.example
└── README.md
```

---

## 13. Environment variables (`.env.example`)

```
# Backend only — never exposed to the browser
GROQ_API_KEY=
GEMINI_API_KEY=
SUPABASE_URL=
SUPABASE_SERVICE_ROLE_KEY=

# Frontend
VITE_API_BASE_URL=http://localhost:8000
```

---

## 14. Build order (tight — guaranteed demo by step 5)

1. **Supabase + seed.** Create project, run schema (§10) + `seed_data.sql`. Get keys.
2. **Rules engine + tools (text-only).** `policy_engine.py`, `tools.py`, and Gemini function-calling in `brain.py`. Expose `POST /chat`. Verify the four flows over text via curl: lookup → resend → refund explanation → escalation. *This is the whole product; prove it before adding voice.*
3. **Escalation logic.** Wire the §7 triggers; confirm risk_flag and "process refund"/date-change all escalate with a clean summary.
4. **STT.** Add Groq Whisper in `stt.py`; expose `POST /voice-turn`.
5. **Frontend.** Talk button → transcript → reply + `speak()`; render the booking card and the escalation summary panel.
6. **Polish.** Identity check, "I didn't catch that," rate-limit handling, loading states.
7. **Stretch.** Deploy (Render + Vercel free), or a Twilio number for a real call.

---

## 15. Demo script + talking points (5–10 min)

- **Case 1 — instant resolution:** verify → look up booking → resend itinerary, and explain a refund policy. Shows safe, grounded action.
- **Case 2 — clean escalation:** a date-change (or refund *processing*) request → bot explains what it sees, declines to act, and hands off with an auto-summary. This is the moment that lands.
- **Architecture:** the three-brains split (LLM routes, rules decide money, stored text grounds explanations) and the act-vs-escalate boundary.
- **Business framing:** bookings earn the money; support and trip-management *retain* the customer. Uniquely tryp: because virtual interlining bundles non-coordinating carriers, **no single airline owns a broken trip — tryp is the only party holding the whole itinerary**, so tryp is the only one who can fix it. That ties the bot to their core product, not a generic cost-saver.
- **What's mocked & why:** bookings, policies, email send, identity — all stubbed; say so plainly and describe the real version.

---

## 16. Roadmap (phase 2+)

- Vector RAG (`pgvector`) once the policy/help base is large; ingest tryp's own help-centre pages.
- Real integrations: booking system, payment/refund processing (behind human approval), real email/SMS.
- Proper identity verification (OTP / account auth).
- Fraud as a richer signal feeding the `risk_flag` (still a flag + rule, not a black box).
- Live streaming STT + barge-in (Deepgram), TTS API, multilingual (8 languages).
- Telephony (Twilio) for real inbound calls; multi-agent orchestration as volume grows.

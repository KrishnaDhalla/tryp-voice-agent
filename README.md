# Tryp Voice Support

A 24/7 voice support agent for tryp.com. Hear a traveller, identify intent, verify them, look up their booking, resolve safe operations instantly, and escalate anything risky to a human with an auto-generated summary.

See [TRYP-VOICE-SUPPORT-ARCHITECTURE.md](./TRYP-VOICE-SUPPORT-ARCHITECTURE.md) for the full design.

## Status

**Slice 1 (text-only) complete.** The `/chat` endpoint exercises all four flows end-to-end:
- Booking lookup with identity verification
- Itinerary resend (mocked)
- Policy explanation (grounded in stored policy text + deterministic rules)
- Escalation with auto-generated summary, written to Supabase

Next slices: voice in (Groq Whisper), React UI, polish.

## Architecture choices

- **LLM brain:** Groq + `llama-3.3-70b-versatile` (the architecture doc named "Gemini Flash"; Groq+Llama is the same role with stronger free-tier quota). Function calling drives the 5-tool API.
- **Deterministic rules:** `policy_engine.py` reads the `policies` table for every refund decision — the LLM never computes refund amounts.
- **Routing-by-rules, not vibes:** `escalation_guard.py` enforces §7 triggers server-side, regardless of what the LLM chose. Belt-and-suspenders on the act-vs-escalate boundary.

## Prerequisites

- Python 3.11
- Supabase project (free tier)
- Groq API key (free tier — https://console.groq.com)
- Node 20 LTS (Slice 3 onward)

## Setup

1. Copy `.env.example` to `.env` and fill in:
   - `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (from Supabase project Settings → API)
   - `GROQ_API_KEY`
2. Provision the DB. In the Supabase SQL editor:
   - Paste and run `seed/schema.sql`
   - Paste and run `seed/seed_data.sql` (5 customers, 8 bookings, 9-row policy matrix; "today" = 2026-06-04)
3. Backend:
   ```powershell
   cd backend
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   uvicorn main:app --port 8001
   ```
4. From a separate terminal at the project root:
   ```powershell
   .\scripts\smoke.ps1 -BaseUrl "http://127.0.0.1:8001"
   ```

> **Note on `localhost`:** uvicorn binds to `127.0.0.1` only. On Windows, PowerShell sometimes resolves `localhost` to `::1` (IPv6) and the request misses. Use `127.0.0.1` explicitly.

## Smoke test scenarios

`scripts/smoke.ps1` hits `/chat` with five canonical scenarios and asserts the right tool calls / side effects:

| # | Input | Expected |
|---|---|---|
| 1 | "Lookup TRYP-A1B2C3, last name Sharma" | `verify_and_lookup_booking` called; booking snapshot returned |
| 2 | "Resend the itinerary" (same session) | `resend_itinerary` called |
| 3 | "What's the cancellation policy?" | `get_policy` and/or `check_refund_eligibility` called |
| 4 | "Move my flight to August 18" | Brain escalates with `issue_type='date_change'`; ticket written |
| 5 | "Lookup TRYP-N7M6L5, last name Banerjee" | `risk_flag` trigger fires; escalation written even if brain doesn't |

The script cleans its own `smoke-*` sessions from `escalations` / `conversations` / `messages` after the run.

## Run unit tests

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
pytest tests/ -q
```

81 tests across `policy_engine`, `escalation_guard`, `tools`, and `/health`. No tests hit Groq or Supabase — all fakes.

## Project layout

```
tryp/
├── backend/
│   ├── main.py                # FastAPI: /chat, /health
│   ├── brain.py               # Groq Llama 3.3 70B + tool-call loop
│   ├── tools.py               # 5 tools: verify, resend, policy, refund, escalate
│   ├── policy_engine.py       # deterministic refund verdicts
│   ├── escalation_guard.py    # §7 trigger enforcement
│   ├── db.py                  # Supabase client wrapper
│   ├── tests/                 # pytest (81 tests)
│   └── requirements.txt
├── seed/
│   ├── schema.sql             # §10 DDL verbatim
│   ├── seed_data.sql          # demo data ("today" = 2026-06-04)
│   └── README.md
├── scripts/
│   └── smoke.ps1              # end-to-end /chat smoke
├── frontend/                  # Slice 3 (empty)
├── .env.example
└── README.md
```

## Known quirks

- **Groq free tier daily token cap (100K).** A single full smoke run uses ~50K because the model is chatty (often double-calls tools). Two full smokes in a day exhausts the quota until the daily reset.
- **`depart_date` midnight-UTC anchor.** `policy_engine` treats `depart_date` as midnight UTC. The seed's `segments` carry real timezone-aware departure times; production should anchor on the first segment's `depart`, not the date column.
- **Llama 3.3 sometimes double-calls tools** (e.g. `resend_itinerary` twice). Idempotent in our mocked implementation; harmless but visible in `tool_calls` output.

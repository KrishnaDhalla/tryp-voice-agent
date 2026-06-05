# Manual smoke: POST /voice-turn

This is a **manual** smoke test — recording audio is interactive, so it is
deliberately not wired into `smoke.ps1`. Run it once after any change to
`stt.py`, the `/voice-turn` endpoint, or the Groq Whisper model id.

## Prerequisites

- Backend running on port 8001:
  ```powershell
  cd backend
  .\.venv\Scripts\Activate.ps1
  uvicorn main:app --port 8001
  ```
- `GROQ_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` set in `.env`.
- `curl` available on PATH (Windows 10+ ships with `curl.exe`).
- A working microphone.

## Step 1 — Record a short audio clip

Say the following sentence into your mic, then save it as `test-audio.webm`
in your home folder. The exact wording matters: the smoke asserts the brain
calls `verify_and_lookup_booking` against a seeded record.

> "Hi, my reference is TRYP-A1B2C3 and my last name is Sharma."

### Option A — Browser recorder (easiest)

1. Open https://online-voice-recorder.com/ (or any browser MediaRecorder
   page) in Chrome.
2. Record the sentence above. Keep it under ~5 seconds.
3. Save the file as `~/test-audio.webm`. If the recorder only exports
   `.mp3` or `.wav` that is fine — pass the actual filename in the curl
   command below; Whisper sniffs the container from the filename.

### Option B — ffmpeg one-liner (PowerShell)

If `ffmpeg` is on PATH and you know your mic's dshow device name:

```powershell
# List devices once to find the name:
ffmpeg -list_devices true -f dshow -i dummy

# Then record 5 seconds (replace <MIC NAME> with your device):
ffmpeg -f dshow -i audio="<MIC NAME>" -t 5 -c:a libopus "$HOME\test-audio.webm"
```

## Step 2 — Hit /voice-turn

From any shell, in the directory containing `test-audio.webm`:

```powershell
curl -X POST http://127.0.0.1:8001/voice-turn `
  -F "session_id=manual-voice-1" `
  -F "audio=@test-audio.webm"
```

(`-F` form-field syntax works in both `curl.exe` and Git Bash `curl`. On
PowerShell, the backtick is the line continuation; on bash use `\`.)

## Step 3 — Expected response

A JSON body with at minimum:

- `transcript` — your spoken sentence, roughly transcribed. Allow for
  small Whisper artifacts (e.g. "TRIP-A1B2C3" instead of "TRYP-A1B2C3").
- `transcript_confidence` — a float roughly in `[0.7, 0.99]` for clean
  audio. Below `0.6` will trigger the `unclear_transcription` escalation.
- `tool_calls` — must include an entry with
  `name == "verify_and_lookup_booking"`.
- `booking.booking_ref == "TRYP-A1B2C3"` — proof the brain ran the
  transcript through the same flow as `/chat`.
- `escalation` — `null` (this is a safe lookup, no escalation expected).

Example (abridged):

```json
{
  "session_id": "manual-voice-1",
  "reply_text": "Got it — I see your Kolkata to Bali trip on 14 May...",
  "booking": {
    "booking_ref": "TRYP-A1B2C3",
    "origin": "Kolkata",
    "destination": "Bali",
    "fare_type": "partial",
    "...": "..."
  },
  "escalation": null,
  "tool_calls": [
    { "name": "verify_and_lookup_booking", "args": { "booking_ref": "TRYP-A1B2C3", "last_name": "Sharma" } }
  ],
  "triggers": [],
  "transcript": "Hi, my reference is TRYP-A1B2C3 and my last name is Sharma.",
  "transcript_confidence": 0.87
}
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `400 "Could not transcribe audio"` | Recording is silent or too short. Re-record. |
| `400 "Empty audio upload"` | The file is empty or `-F "audio=@..."` path is wrong. |
| `503 "GROQ_API_KEY not configured"` | `.env` not loaded — restart uvicorn from the `backend/` dir. |
| `502 "STT error: ..."` | Groq rate limit or transient network issue. Wait and retry. |
| Transcript has `TRIP` instead of `TRYP` | Acceptable — Whisper struggles with the made-up brand name. The brain still picks up `A1B2C3`. |
| `triggers` contains `unclear_transcription` | Mic too quiet or noisy. Re-record closer to the mic. |

## Why this isn't in `smoke.ps1`

`smoke.ps1` is the green-build gate and must run hands-off. Recording
audio requires a human, and committing a binary `.webm` fixture would
either bloat the repo or test Whisper against a synthetic file we
generated ourselves (proving nothing). The unit tests in
`backend/tests/test_stt.py` cover the parsing/confidence logic
hermetically; this recipe covers the end-to-end Groq + brain path.

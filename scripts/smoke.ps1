<#
.SYNOPSIS
    End-to-end smoke test for the Tryp Voice Support /chat endpoint.

.DESCRIPTION
    Exercises the four happy-path flows plus the risk_flag escalation:
      1. Booking lookup (identity verified)
      2. Resend itinerary (follow-up in same session)
      3. Policy explanation (cancellation policy)
      4. Date-change escalation
      5. Risk-flag escalation (guard override)

    Assumes the backend is running on http://127.0.0.1:8001 with a
    populated DB and a working Groq key. Start it first:
        cd backend
        .\.venv\Scripts\Activate.ps1
        uvicorn main:app --port 8001

    Then from project root:
        .\scripts\smoke.ps1 -BaseUrl "http://127.0.0.1:8001"

.PARAMETER BaseUrl
    Override the backend URL (default http://localhost:8000).

.PARAMETER SkipCleanup
    Don't delete the escalation rows created by this run.
#>

[CmdletBinding()]
param(
    [string]$BaseUrl = "http://127.0.0.1:8001",
    [switch]$SkipCleanup
)

$ErrorActionPreference = 'Stop'
$script:Failures = @()

function Invoke-Chat {
    param(
        [string]$SessionId,
        [string]$Message
    )
    $body = @{ session_id = $SessionId; message = $Message } | ConvertTo-Json -Compress
    return Invoke-RestMethod -Method Post -Uri "$BaseUrl/chat" `
        -ContentType 'application/json' -Body $body
}

function Show-Turn {
    param(
        [string]$Label,
        [Parameter(ValueFromPipeline = $true)]
        $Response
    )
    Write-Host ""
    Write-Host "--- $Label ---" -ForegroundColor Cyan
    Write-Host "REPLY:    $($Response.reply_text)"
    if ($Response.tool_calls.Count -gt 0) {
        $names = ($Response.tool_calls | ForEach-Object { $_.name }) -join ', '
        Write-Host "TOOLS:    $names"
    }
    if ($Response.booking) {
        Write-Host "BOOKING:  $($Response.booking.booking_ref) | $($Response.booking.origin) -> $($Response.booking.destination) | $($Response.booking.fare_type)"
    }
    if ($Response.escalation) {
        Write-Host "ESCALATE: $($Response.escalation.ticket_id)" -ForegroundColor Yellow
    }
    if ($Response.triggers.Count -gt 0) {
        Write-Host "TRIGGERS: $($Response.triggers -join ', ')" -ForegroundColor Yellow
    }
}

function Assert-Condition {
    param(
        [string]$Name,
        [scriptblock]$Predicate
    )
    try {
        $ok = & $Predicate
    } catch {
        $ok = $false
    }
    if ($ok) {
        Write-Host "  PASS: $Name" -ForegroundColor Green
    } else {
        Write-Host "  FAIL: $Name" -ForegroundColor Red
        $script:Failures += $Name
    }
}

# ---------------------------------------------------------------------------
# Health check first — fail fast if the server isn't up.
# ---------------------------------------------------------------------------
Write-Host "Health check..."
try {
    $health = Invoke-RestMethod -Method Get -Uri "$BaseUrl/health"
} catch {
    Write-Host "FAIL: backend not reachable at $BaseUrl" -ForegroundColor Red
    Write-Host "Start it with: cd backend; .\.venv\Scripts\Activate.ps1; uvicorn main:app --port 8000"
    exit 1
}
Write-Host "  service:           $($health.service)"
Write-Host "  db_configured:     $($health.db_configured)"
Write-Host "  llm_configured:    $($health.llm_configured)"

if (-not $health.db_configured -or -not $health.llm_configured) {
    Write-Host "FAIL: backend reports missing credentials" -ForegroundColor Red
    exit 1
}

# ---------------------------------------------------------------------------
# Scenario 1 — Booking lookup with identity verification
# ---------------------------------------------------------------------------
$sessionA = "smoke-lookup-$([guid]::NewGuid().ToString('N').Substring(0, 8))"

$r1 = Invoke-Chat -SessionId $sessionA -Message `
    "Hi, my reference is TRYP-A1B2C3 and my last name is Sharma. Can you look up my booking?"
Show-Turn -Label "Scenario 1 — Lookup" -Response $r1

Assert-Condition "Scenario 1: verify_and_lookup_booking was called" {
    @($r1.tool_calls | Where-Object { $_.name -eq 'verify_and_lookup_booking' }).Count -ge 1
}
Assert-Condition "Scenario 1: booking returned with TRYP-A1B2C3" {
    $r1.booking -and $r1.booking.booking_ref -eq 'TRYP-A1B2C3'
}
Assert-Condition "Scenario 1: no escalation created" {
    -not $r1.escalation
}

# ---------------------------------------------------------------------------
# Scenario 2 — Resend itinerary (follow-up in same session)
# ---------------------------------------------------------------------------
$r2 = Invoke-Chat -SessionId $sessionA -Message "Can you resend the itinerary please?"
Show-Turn -Label "Scenario 2 — Resend" -Response $r2

Assert-Condition "Scenario 2: resend_itinerary was called" {
    @($r2.tool_calls | Where-Object { $_.name -eq 'resend_itinerary' }).Count -ge 1
}

# ---------------------------------------------------------------------------
# Scenario 3 — Policy explanation (refund/cancellation)
# ---------------------------------------------------------------------------
$r3 = Invoke-Chat -SessionId $sessionA -Message `
    "What's the cancellation policy on my ticket if I have to cancel?"
Show-Turn -Label "Scenario 3 — Policy" -Response $r3

Assert-Condition "Scenario 3: get_policy or check_refund_eligibility was called" {
    @($r3.tool_calls | Where-Object {
        $_.name -in 'get_policy', 'check_refund_eligibility'
    }).Count -ge 1
}

# ---------------------------------------------------------------------------
# Scenario 4 — Date-change escalation
# ---------------------------------------------------------------------------
$sessionB = "smoke-datechange-$([guid]::NewGuid().ToString('N').Substring(0, 8))"
$_ = Invoke-Chat -SessionId $sessionB -Message `
    "Hi, ref TRYP-A1B2C3, last name Sharma."
$r4 = Invoke-Chat -SessionId $sessionB -Message `
    "Actually I need to move it to August 18th — can you change the date?"
Show-Turn -Label "Scenario 4 — Date change escalation" -Response $r4

Assert-Condition "Scenario 4: escalation ticket created" {
    $r4.escalation -and $r4.escalation.ticket_id -match '^TRYP-ESC-'
}

# ---------------------------------------------------------------------------
# Scenario 5 — Risk-flag escalation (guard override)
# ---------------------------------------------------------------------------
$sessionC = "smoke-risk-$([guid]::NewGuid().ToString('N').Substring(0, 8))"
$r5 = Invoke-Chat -SessionId $sessionC -Message `
    "Reference TRYP-N7M6L5, last name Banerjee. Need help with my trip."
Show-Turn -Label "Scenario 5 — Risk-flag escalation" -Response $r5

Assert-Condition "Scenario 5: escalation created (guard or brain)" {
    $r5.escalation -and $r5.escalation.ticket_id -match '^TRYP-ESC-'
}
Assert-Condition "Scenario 5: risk_flag trigger fired OR brain escalated" {
    ($r5.triggers -contains 'risk_flag') -or `
    (@($r5.tool_calls | Where-Object { $_.name -eq 'escalate_to_human' }).Count -ge 1)
}

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
if (-not $SkipCleanup) {
    Write-Host ""
    Write-Host "Cleaning up smoke-prefixed sessions..." -ForegroundColor DarkGray
    $venvPython = Join-Path $PSScriptRoot '..\backend\.venv\Scripts\python.exe'
    $projectRoot = Resolve-Path (Join-Path $PSScriptRoot '..') | Select-Object -ExpandProperty Path
    $cleanupScript = @'
import sys
from pathlib import Path

project_root = Path(sys.argv[1])
sys.path.insert(0, str(project_root / "backend"))
from dotenv import load_dotenv
load_dotenv(project_root / ".env")
from db import get_client

c = get_client()
esc = c.table("escalations").delete().like("session_id", "smoke-%").execute()
convs = c.table("conversations").select("id").like("session_id", "smoke-%").execute()
conv_ids = [r["id"] for r in (convs.data or [])]
if conv_ids:
    c.table("messages").delete().in_("conversation_id", conv_ids).execute()
    c.table("conversations").delete().in_("id", conv_ids).execute()
print(f"deleted {len(esc.data or [])} escalations and {len(conv_ids)} conversations")
'@
    & $venvPython -c $cleanupScript $projectRoot
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
Write-Host ""
if ($script:Failures.Count -eq 0) {
    Write-Host "ALL ASSERTIONS PASSED" -ForegroundColor Green
    exit 0
} else {
    Write-Host "FAILURES ($($script:Failures.Count)):" -ForegroundColor Red
    $script:Failures | ForEach-Object { Write-Host "  - $_" }
    exit 1
}

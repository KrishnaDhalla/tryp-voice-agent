"""LLM-callable tools layer.

Each function is a plain Python tool that the brain (Step 6) will wrap
for Gemini function calling. Tools do NOT make judgment calls: refund
math lives in `policy_engine`, escalation routing lives in
`escalation_guard`. These wrappers do DB lookups, formatting, and the
mocked itinerary-resend, then return strict Pydantic models so the
brain's schemas can mirror them 1:1.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional
import secrets

from pydantic import BaseModel, ConfigDict, Field, field_serializer

import db
from policy_engine import RefundVerdict, check_refund_eligibility as _check_eligibility


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

# Ticket id format: TRYP-ESC-<8 uppercase hex chars>. 4 random bytes hex-
# encoded gives 8 chars, ~4 billion possibilities — plenty for the demo.
_TICKET_PREFIX: str = "TRYP-ESC-"
_TICKET_RANDOM_BYTES: int = 4

# Email mask format: first character + "***@" + domain. Keeps it
# recognisable without leaking the full local-part.
_EMAIL_MASK_TEMPLATE: str = "{first}***@{domain}"

# Defaults returned when get_policy doesn't find a matching row. Decimal
# null for change_fee (rather than 0) so callers can distinguish "no
# policy on file" from "explicitly zero".
_EMPTY_RULES: dict[str, Any] = {
    "refundable": False,
    "cancel_window_hr": 0,
    "refund_percent": 0,
    "change_allowed": False,
    "change_fee": None,
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _require_client(client: Any) -> Any:
    """Return the injected client or fall back to the cached Supabase one."""
    if client is not None:
        return client
    real = db.get_client()
    if real is None:
        raise RuntimeError("Supabase not configured")
    return real


def _fetch_one(client: Any, table: str, filters: dict[str, Any]) -> Optional[dict]:
    """Run `select * from <table> where k=v and ...`; return the first row."""
    query = client.table(table).select("*")
    for column, value in filters.items():
        query = query.eq(column, value)
    response = query.execute()
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def _fetch_latest_confirmed_booking_for_email(
    client: Any, email: str
) -> Optional[dict]:
    """Look up the customer by email, then their most recent confirmed booking.

    Two queries rather than a join because PostgREST joins via Supabase-py
    add complexity the fake client would have to mirror. Two simple
    lookups keep the test surface tiny.
    """
    customer = _fetch_one(client, "customers", {"email": email})
    if customer is None:
        return None
    bookings_resp = (
        client.table("bookings")
        .select("*")
        .eq("customer_id", customer["id"])
        .eq("status", "confirmed")
        .execute()
    )
    rows = getattr(bookings_resp, "data", None) or []
    if not rows:
        return None
    # Latest by depart_date desc, falling back to created_at if available.
    def _sort_key(row: dict) -> str:
        return str(
            row.get("depart_date") or row.get("created_at") or ""
        )

    rows = sorted(rows, key=_sort_key, reverse=True)
    return rows[0]


def _parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    return None


def _coerce_segments(value: Any) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    # Supabase usually returns jsonb decoded; if it ever arrives as a
    # JSON string, decode defensively.
    if isinstance(value, str):
        import json
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return decoded if isinstance(decoded, list) else []
    return []


def _mask_email(email: str) -> str:
    """Return a privacy-safe rendering of `email`: first char + ***@domain.

    Handles short local-parts like "a@x.com" without index errors and
    falls back to a generic mask if the address looks malformed.
    """
    if not email or "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    if not local:
        return f"***@{domain}"
    return _EMAIL_MASK_TEMPLATE.format(first=local[0], domain=domain)


def _names_match(a: str, b: str) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


# ---------------------------------------------------------------------------
# Input / Output models
# ---------------------------------------------------------------------------


class BookingSnapshot(BaseModel):
    """The booking surface we hand back to the brain.

    Field order mirrors §10. `segments` stays a list[dict] because it's
    a jsonb column carrying multi-leg interlining info the LLM may quote
    back verbatim.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    booking_ref: str
    status: str
    origin: str
    destination: str
    segments: list[dict]
    depart_date: date
    return_date: Optional[date]
    fare_type: str
    total_price: Decimal
    currency: str

    @field_serializer("total_price")
    def _serialize_total_price(self, value: Decimal) -> float:
        return float(value)


class VerifyLookupInput(BaseModel):
    booking_ref: Optional[str] = None
    email: Optional[str] = None
    last_name: str


class VerifyLookupOutput(BaseModel):
    found: bool
    identity_ok: bool
    booking: Optional[BookingSnapshot] = None
    customer_risk_flag: bool
    must_escalate: bool
    reason: str


class ResendInput(BaseModel):
    booking_ref: str


class ResendOutput(BaseModel):
    sent: bool
    sent_to: Optional[str] = None
    reason: str


class GetPolicyInput(BaseModel):
    topic: Literal["cancellation", "refund", "date_change"]
    fare_type: Literal["refundable", "partial", "non_refundable"]


class StructuredRules(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    refundable: bool
    cancel_window_hr: int
    refund_percent: int
    change_allowed: bool
    change_fee: Optional[Decimal]

    @field_serializer("change_fee")
    def _serialize_change_fee(self, value: Optional[Decimal]) -> Optional[float]:
        return float(value) if value is not None else None


class GetPolicyOutput(BaseModel):
    policy_text: str
    structured_rules: StructuredRules
    found: bool


class RefundEligibilityInput(BaseModel):
    booking_ref: str


class EscalateInput(BaseModel):
    booking_ref: Optional[str] = None
    issue_type: Literal[
        "date_change", "refund", "complaint", "identity", "unclear", "other"
    ]
    summary: str
    session_id: Optional[str] = None
    transcript: Optional[str] = None


class EscalateOutput(BaseModel):
    ticket_id: str
    created_at: datetime


# ---------------------------------------------------------------------------
# Tool: verify_and_lookup_booking
# ---------------------------------------------------------------------------


def _build_booking_snapshot(booking: dict) -> BookingSnapshot:
    depart = _parse_date(booking.get("depart_date"))
    if depart is None:
        # Defensive: the schema requires depart_date NOT NULL, but the
        # snapshot's Pydantic constraint is non-optional too.
        raise ValueError("booking row missing depart_date")
    return BookingSnapshot(
        booking_ref=booking["booking_ref"],
        status=booking.get("status") or "",
        origin=booking.get("origin") or "",
        destination=booking.get("destination") or "",
        segments=_coerce_segments(booking.get("segments")),
        depart_date=depart,
        return_date=_parse_date(booking.get("return_date")),
        fare_type=booking.get("fare_type") or "",
        total_price=Decimal(str(booking.get("total_price") or "0")),
        currency=booking.get("currency") or "",
    )


def verify_and_lookup_booking(
    args: VerifyLookupInput, *, client: Any = None
) -> VerifyLookupOutput:
    """Look up a booking by ref or email, then verify last name matches.

    Identity-failure responses deliberately do NOT include the booking
    snapshot — but DO confirm a booking exists, so the LLM can frame a
    retry ("I do see a booking under that reference; could you check the
    spelling of the last name?").
    """
    if not args.booking_ref and not args.email:
        return VerifyLookupOutput(
            found=False,
            identity_ok=False,
            booking=None,
            customer_risk_flag=False,
            must_escalate=False,
            reason="Need booking reference or email to look up.",
        )

    client = _require_client(client)

    if args.booking_ref:
        booking = _fetch_one(client, "bookings", {"booking_ref": args.booking_ref})
    else:
        booking = _fetch_latest_confirmed_booking_for_email(client, args.email or "")

    if booking is None:
        return VerifyLookupOutput(
            found=False,
            identity_ok=False,
            booking=None,
            customer_risk_flag=False,
            must_escalate=False,
            reason="No booking found matching that reference.",
        )

    customer = _fetch_one(client, "customers", {"id": booking.get("customer_id")})
    risk_flag = bool((customer or {}).get("risk_flag"))

    if not _names_match(args.last_name, (customer or {}).get("last_name", "")):
        return VerifyLookupOutput(
            found=True,
            identity_ok=False,
            booking=None,
            customer_risk_flag=risk_flag,
            must_escalate=False,
            reason="Identity check failed — last name does not match.",
        )

    snapshot = _build_booking_snapshot(booking)
    reason = (
        "Booking found; security review required."
        if risk_flag
        else "Booking found and identity verified."
    )
    return VerifyLookupOutput(
        found=True,
        identity_ok=True,
        booking=snapshot,
        customer_risk_flag=risk_flag,
        must_escalate=risk_flag,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Tool: resend_itinerary
# ---------------------------------------------------------------------------


def resend_itinerary(args: ResendInput, *, client: Any = None) -> ResendOutput:
    """Mocked itinerary resend: validate booking, mask email, no real send."""
    client = _require_client(client)
    booking = _fetch_one(client, "bookings", {"booking_ref": args.booking_ref})
    if booking is None:
        return ResendOutput(sent=False, sent_to=None, reason="Booking not found.")

    customer = _fetch_one(client, "customers", {"id": booking.get("customer_id")})
    email = (customer or {}).get("email") or ""
    masked = _mask_email(email) if email else None
    return ResendOutput(
        sent=True,
        sent_to=masked,
        reason="Itinerary re-sent to the email on file.",
    )


# ---------------------------------------------------------------------------
# Tool: get_policy
# ---------------------------------------------------------------------------


def get_policy(args: GetPolicyInput, *, client: Any = None) -> GetPolicyOutput:
    """Single-row policy lookup. Returns text + structured rules."""
    client = _require_client(client)
    row = _fetch_one(
        client, "policies", {"topic": args.topic, "fare_type": args.fare_type}
    )
    if row is None:
        return GetPolicyOutput(
            policy_text="",
            structured_rules=StructuredRules(**_EMPTY_RULES),
            found=False,
        )

    change_fee_raw = row.get("change_fee")
    change_fee: Optional[Decimal] = (
        Decimal(str(change_fee_raw)) if change_fee_raw is not None else None
    )
    rules = StructuredRules(
        refundable=bool(row.get("refundable")),
        cancel_window_hr=int(row.get("cancel_window_hr") or 0),
        refund_percent=int(row.get("refund_percent") or 0),
        change_allowed=bool(row.get("change_allowed")),
        change_fee=change_fee,
    )
    return GetPolicyOutput(
        policy_text=row.get("policy_text") or "",
        structured_rules=rules,
        found=True,
    )


# ---------------------------------------------------------------------------
# Tool: check_refund_eligibility (thin wrapper)
# ---------------------------------------------------------------------------


def check_refund_eligibility(
    args: RefundEligibilityInput,
    *,
    client: Any = None,
    now: Optional[datetime] = None,
) -> RefundVerdict:
    """Pass-through to the deterministic engine — no judgment added here."""
    return _check_eligibility(args.booking_ref, now=now, client=client)


# ---------------------------------------------------------------------------
# Tool: escalate_to_human
# ---------------------------------------------------------------------------


def _new_ticket_id() -> str:
    return _TICKET_PREFIX + secrets.token_hex(_TICKET_RANDOM_BYTES).upper()


def _parse_created_at(value: Any) -> datetime:
    """Supabase returns timestamptz as ISO string. Parse it to a datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        # PostgREST returns e.g. "2026-06-04T12:34:56.789012+00:00"; the
        # Python parser handles +00:00. Replace trailing "Z" defensively.
        cleaned = value.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    return datetime.now(timezone.utc)


def escalate_to_human(args: EscalateInput, *, client: Any = None) -> EscalateOutput:
    """Insert an escalation row and return the ticket id + created_at."""
    client = _require_client(client)
    ticket_id = _new_ticket_id()
    payload = {
        "ticket_id": ticket_id,
        "booking_ref": args.booking_ref,
        "session_id": args.session_id,
        "issue_type": args.issue_type,
        "summary": args.summary,
        "transcript": args.transcript,
        "status": "open",
    }
    response = client.table("escalations").insert(payload).execute()
    rows = getattr(response, "data", None) or []
    created_at_raw = (rows[0] if rows else {}).get("created_at") if rows else None
    created_at = _parse_created_at(created_at_raw)
    return EscalateOutput(ticket_id=ticket_id, created_at=created_at)


# ---------------------------------------------------------------------------
# Registry — what the brain (Step 6) will introspect to build tool schemas.
# ---------------------------------------------------------------------------


TOOLS: dict[str, tuple[Any, type[BaseModel], type[BaseModel]]] = {
    "verify_and_lookup_booking": (
        verify_and_lookup_booking,
        VerifyLookupInput,
        VerifyLookupOutput,
    ),
    "resend_itinerary": (resend_itinerary, ResendInput, ResendOutput),
    "get_policy": (get_policy, GetPolicyInput, GetPolicyOutput),
    "check_refund_eligibility": (
        check_refund_eligibility,
        RefundEligibilityInput,
        RefundVerdict,
    ),
    "escalate_to_human": (escalate_to_human, EscalateInput, EscalateOutput),
}

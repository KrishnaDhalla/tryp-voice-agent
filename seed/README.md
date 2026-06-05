# Seed

Mock data for the Supabase Postgres backing the Tryp voice support demo.

## How to apply

In the Supabase SQL editor (or any Postgres client connected to your project):

1. Run `schema.sql` first to create the tables.
2. Run `seed_data.sql` to populate customers, bookings, and the policies matrix.

Both files are idempotent only insofar as a clean database is assumed. Re-running
`seed_data.sql` on top of itself will insert duplicates and fail on the
`bookings.booking_ref` unique constraint. Drop and recreate the tables (or
truncate them) before re-seeding.

## What you get

- 5 customers, one of them flagged with `risk_flag = true` (Rohan Banerjee) so
  the escalation guard has a real row to trigger on.
- 8 bookings spread across `refundable`, `partial`, and `non_refundable` fares,
  with depart dates in the past, within 24 hours of `2026-06-04`, and several
  months out. This lets the cancel-window logic produce meaningful verdicts.
- A 3x3 `policies` matrix (`cancellation`, `refund`, `date_change` x the three
  fare types) with human-readable `policy_text` the bot reads aloud.

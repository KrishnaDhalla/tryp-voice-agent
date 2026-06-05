-- Seed data for tryp voice support demo.
-- "Today" = 2026-06-04 for date arithmetic.

-- ---------------------------------------------------------------------------
-- customers
-- ---------------------------------------------------------------------------
insert into customers (full_name, last_name, email, phone, risk_flag, risk_reason) values
  ('Aarav Sharma',        'Sharma',  'aarav.sharma@example.com',    '+91-9810012345', false, null),
  ('Priya Iyer',           'Iyer',    'priya.iyer@example.com',      '+91-9900123456', false, null),
  ('Daniel Mueller',       'Mueller', 'daniel.mueller@example.de',   '+49-15112345678', false, null),
  ('Sofia Alvarez',        'Alvarez', 'sofia.alvarez@example.com',   '+34-600123456',  false, null),
  ('Rohan Banerjee',       'Banerjee','rohan.banerjee@example.com',  '+91-9830098765', true,  'Multiple chargeback disputes in last 90 days');

-- ---------------------------------------------------------------------------
-- bookings
-- Customer ids correspond to insert order above:
--   1 = Aarav Sharma, 2 = Priya Iyer, 3 = Daniel Mueller,
--   4 = Sofia Alvarez, 5 = Rohan Banerjee (risk)
-- Mix of past, near-term (within 24h of 2026-06-04), and far-future dates
-- to exercise cancel-window logic.
-- ---------------------------------------------------------------------------
insert into bookings (booking_ref, customer_id, status, origin, destination, segments, depart_date, return_date, fare_type, total_price, currency) values
  -- Far-future, refundable: DEL -> DXB -> BKK (virtual interlining, two carriers)
  ('TRYP-A1B2C3', 1, 'confirmed', 'DEL', 'BKK',
    '[
      {"flight_no":"EK513","carrier":"Emirates","from":"DEL","to":"DXB","depart":"2026-08-12T03:55:00+05:30","arrive":"2026-08-12T06:05:00+04:00"},
      {"flight_no":"EK372","carrier":"Emirates","from":"DXB","to":"BKK","depart":"2026-08-12T09:40:00+04:00","arrive":"2026-08-12T18:55:00+07:00"}
    ]'::jsonb,
    date '2026-08-12', date '2026-08-26', 'refundable', 78500, 'INR'),

  -- Near-term (~18 hours away), partial fare: BOM -> SIN on two carriers
  ('TRYP-X7Y8Z9', 2, 'confirmed', 'BOM', 'SIN',
    '[
      {"flight_no":"AI348","carrier":"Air India","from":"BOM","to":"MAA","depart":"2026-06-04T18:30:00+05:30","arrive":"2026-06-04T20:15:00+05:30"},
      {"flight_no":"SQ523","carrier":"Singapore Airlines","from":"MAA","to":"SIN","depart":"2026-06-04T22:45:00+05:30","arrive":"2026-06-05T06:30:00+08:00"}
    ]'::jsonb,
    date '2026-06-04', date '2026-06-11', 'partial', 42300, 'INR'),

  -- Far-future, non-refundable: CCU -> DPS via KUL
  ('TRYP-K4L5M6', 1, 'confirmed', 'CCU', 'DPS',
    '[
      {"flight_no":"AK64","carrier":"AirAsia","from":"CCU","to":"KUL","depart":"2026-09-03T22:10:00+05:30","arrive":"2026-09-04T06:25:00+08:00"},
      {"flight_no":"QZ501","carrier":"Indonesia AirAsia","from":"KUL","to":"DPS","depart":"2026-09-04T09:15:00+08:00","arrive":"2026-09-04T12:10:00+08:00"}
    ]'::jsonb,
    date '2026-09-03', date '2026-09-17', 'non_refundable', 31900, 'INR'),

  -- Past trip (already completed): FRA -> GOI via DOH
  ('TRYP-P9Q8R7', 3, 'completed', 'FRA', 'GOI',
    '[
      {"flight_no":"QR70","carrier":"Qatar Airways","from":"FRA","to":"DOH","depart":"2026-02-14T22:25:00+01:00","arrive":"2026-02-15T06:00:00+03:00"},
      {"flight_no":"QR556","carrier":"Qatar Airways","from":"DOH","to":"GOI","depart":"2026-02-15T08:35:00+03:00","arrive":"2026-02-15T15:20:00+05:30"}
    ]'::jsonb,
    date '2026-02-14', date '2026-02-28', 'partial', 1180, 'USD'),

  -- Near-term (~8 hours away), refundable: BLR -> LHR via DOH
  ('TRYP-S3T4U5', 4, 'confirmed', 'BLR', 'LHR',
    '[
      {"flight_no":"QR575","carrier":"Qatar Airways","from":"BLR","to":"DOH","depart":"2026-06-04T08:50:00+05:30","arrive":"2026-06-04T10:55:00+03:00"},
      {"flight_no":"BA6","carrier":"British Airways","from":"DOH","to":"LHR","depart":"2026-06-04T14:20:00+03:00","arrive":"2026-06-04T19:35:00+01:00"}
    ]'::jsonb,
    date '2026-06-04', date '2026-06-18', 'refundable', 1450, 'USD'),

  -- Far-future, partial: MAD -> DEL via IST
  ('TRYP-V2W3X4', 4, 'confirmed', 'MAD', 'DEL',
    '[
      {"flight_no":"TK1856","carrier":"Turkish Airlines","from":"MAD","to":"IST","depart":"2026-11-05T11:30:00+01:00","arrive":"2026-11-05T17:25:00+03:00"},
      {"flight_no":"TK716","carrier":"Turkish Airlines","from":"IST","to":"DEL","depart":"2026-11-05T20:10:00+03:00","arrive":"2026-11-06T06:55:00+05:30"}
    ]'::jsonb,
    date '2026-11-05', date '2026-11-19', 'partial', 690, 'USD'),

  -- Far-future, non-refundable, RISK customer: DEL -> JFK via AUH
  ('TRYP-N7M6L5', 5, 'confirmed', 'DEL', 'JFK',
    '[
      {"flight_no":"EY217","carrier":"Etihad","from":"DEL","to":"AUH","depart":"2026-07-22T04:35:00+05:30","arrive":"2026-07-22T06:50:00+04:00"},
      {"flight_no":"AA293","carrier":"American Airlines","from":"AUH","to":"JFK","depart":"2026-07-22T09:45:00+04:00","arrive":"2026-07-22T15:40:00-04:00"}
    ]'::jsonb,
    date '2026-07-22', date '2026-08-05', 'non_refundable', 92400, 'INR'),

  -- Past trip: HYD -> CDG via AMS (refundable)
  ('TRYP-D8E9F1', 2, 'completed', 'HYD', 'CDG',
    '[
      {"flight_no":"KL876","carrier":"KLM","from":"HYD","to":"AMS","depart":"2026-03-10T02:30:00+05:30","arrive":"2026-03-10T07:55:00+01:00"},
      {"flight_no":"AF1240","carrier":"Air France","from":"AMS","to":"CDG","depart":"2026-03-10T10:30:00+01:00","arrive":"2026-03-10T11:45:00+01:00"}
    ]'::jsonb,
    date '2026-03-10', date '2026-03-24', 'refundable', 64200, 'INR');

-- ---------------------------------------------------------------------------
-- policies — full matrix of topic x fare_type (3 x 3 = 9 rows)
-- ---------------------------------------------------------------------------
insert into policies (topic, fare_type, refundable, cancel_window_hr, refund_percent, change_allowed, change_fee, policy_text) values
  -- cancellation
  ('cancellation', 'refundable',     true,  24, 100, true,  0,
    'Refundable fares can be cancelled free of charge up to 24 hours before departure. Cancel within that window and you receive a full refund to your original payment method.'),
  ('cancellation', 'partial',        true,  12, 50,  true,  2000,
    'Partial fares can be cancelled up to 12 hours before departure for a 50 percent refund. Cancellations made later than 12 hours before departure are non-refundable.'),
  ('cancellation', 'non_refundable', false, 0,  0,   false, 0,
    'Non-refundable fares cannot be cancelled for a refund. The booking can be voided but no money will be returned.'),

  -- refund
  ('refund', 'refundable',     true,  24, 100, true,  0,
    'Refundable bookings are eligible for a 100 percent refund when cancelled within the allowed window. Refunds are processed back to the original payment method within 7 to 10 business days.'),
  ('refund', 'partial',        true,  12, 50,  true,  2000,
    'Partial fares are eligible for a 50 percent refund when cancelled at least 12 hours before departure. Outside that window the fare is non-refundable.'),
  ('refund', 'non_refundable', false, 0,  0,   false, 0,
    'Non-refundable fares are not eligible for any refund. Taxes and statutory fees may be refundable on written request via support.'),

  -- date_change
  ('date_change', 'refundable',     true,  24, 100, true,  0,
    'Date changes on refundable fares are allowed at no fee, subject to fare difference between the original and new flights.'),
  ('date_change', 'partial',        true,  12, 50,  true,  2000,
    'Date changes on partial fares are allowed for a flat change fee of INR 2000 per passenger, plus any fare difference. Changes must be requested at least 12 hours before departure.'),
  ('date_change', 'non_refundable', false, 0,  0,   false, 0,
    'Date changes are not permitted on non-refundable fares. A new booking would need to be made.');

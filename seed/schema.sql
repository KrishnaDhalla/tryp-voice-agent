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

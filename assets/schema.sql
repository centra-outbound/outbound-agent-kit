-- Customer-owned state for the outbound agent kit. One database for every
-- list and campaign: the prospect registry is shared so overlap is visible.

create table if not exists meta (key text primary key, value text not null);

-- One row per real person, as far as we can tell.
create table if not exists persons (
  id            text primary key,
  display_name  text,
  company       text,
  created_at    text not null
);

-- Ways to recognise a person. A verified alias is proof of identity.
create table if not exists aliases (
  person_id  text not null references persons(id),
  kind       text not null check (kind in ('email','linkedin')),
  value      text not null,                -- normalised
  verified   integer not null default 0,
  source     text,
  primary key (kind, value)
);
create index if not exists aliases_person on aliases (person_id);

-- Where each person was seen. Provider IDs are never compared across providers.
create table if not exists sightings (
  person_id    text not null references persons(id),
  provider     text not null,
  provider_id  text not null,
  list_id      text not null,
  seen_at      text not null,
  primary key (provider, provider_id, list_id)
);

create table if not exists lists (
  id           text primary key,
  name         text not null unique,
  source       text not null,
  imported_at  text not null
);

create table if not exists list_members (
  list_id         text not null references lists(id),
  person_id       text not null references persons(id),
  classification  text not null,
  primary key (list_id, person_id)
);

-- Records that might be someone we already know. Never merged automatically.
create table if not exists reviews (
  id          integer primary key autoincrement,
  list_id     text not null references lists(id),
  record      text not null,              -- the imported record, as JSON
  candidates  text not null,              -- person ids it might be, as JSON
  reason      text not null,
  resolved    integer not null default 0
);

create table if not exists suppressed (
  person_id  text primary key references persons(id),
  reason     text,
  at         text not null
);

create table if not exists campaigns (
  id          text primary key,
  name        text not null unique,
  channel     text not null check (channel in ('linkedin','email')),
  created_at  text not null
);

create table if not exists enrollments (
  campaign_id  text not null references campaigns(id),
  person_id    text not null references persons(id),
  state        text not null check (state in ('active','completed','stopped')),
  account_id   text,                       -- the sender, kept for the whole conversation
  stop_reason  text,
  primary key (campaign_id, person_id)
);
create index if not exists enrollments_person on enrollments (person_id, state);

-- A planned send. The id is the idempotency key sent to the gateway.
-- step 1 is the first message; 2 and above are follow-ups in the same conversation.
create table if not exists actions (
  id              text primary key,
  campaign_id     text not null references campaigns(id),
  person_id       text not null references persons(id),
  step            integer not null default 1,
  account_id      text not null,
  tool_id         text not null,
  args            text not null,           -- JSON
  due_at          text not null,
  approved        integer not null default 0,
  status          text not null default 'planned'
                  check (status in ('planned','claimed','sent','failed','unknown','cancelled')),
  claimed_by      text,
  lease_until     text,
  execution_id    text,
  thread_ref      text,                    -- chat id returned by the send, to recognise the reply
  charged_micros  integer,
  error           text,
  updated_at      text not null
);
create index if not exists actions_due on actions (status, due_at);
create index if not exists actions_account_day on actions (account_id, due_at);

-- Every known contact with a person, from our own sends or recovered from the gateway.
create table if not exists contact_log (
  person_id     text not null references persons(id),
  channel       text not null,
  at            text not null,
  status        text not null,             -- completed, unknown_outcome, pending
  execution_id  text not null,
  origin        text not null check (origin in ('local','gateway')),
  primary key (person_id, execution_id)
);

-- Replies received from people we know. A reply stops that person's campaigns.
create table if not exists replies (
  event_id    integer primary key,         -- the gateway event id: one row per event, however often it is polled
  person_id   text not null references persons(id),
  channel     text not null,
  account_id  text not null,
  thread_ref  text,                        -- chat id or email id, to read and answer the message
  at          text not null,
  handled     integer not null default 0   -- set by the agent once it has dealt with the reply
);
create index if not exists replies_open on replies (handled, at);

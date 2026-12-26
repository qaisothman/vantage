-- Tables of the app and the server, and who may touch them.
--
-- The grants say which actions the signed-in app may take, the policies say on which rows: only the owner's own.
-- `anon` gets no table at all. The server has no account here: it calls the functions in the next migration with its
-- bridge secret. A table without a grant (audit, decisions, backups) is reachable through those functions only.

-- ------------------------------------------------------------ keys, outside the Data API
create schema private;
revoke all on schema private from public;

create table private.bridge_owner (               -- the account the server works for, and its secret as a hash
  owner       uuid primary key references auth.users on delete cascade,
  secret_hash bytea not null unique,
  created_at  timestamptz not null default now()
);
create table private.widget_keys (                -- one read key per phone, so a widget works without a sign-in
  key_hash    bytea primary key,
  owner       uuid not null references auth.users on delete cascade,
  created_at  timestamptz not null default now()
);
create index widget_keys_owner on private.widget_keys (owner);

-- ------------------------------------------------------------ orders
create table public.bridge_proposals (
  id              text primary key,
  owner           uuid not null references auth.users on delete cascade,
  created_at      timestamptz not null,
  updated_at      timestamptz not null default now(),
  expires_at      timestamptz not null,
  status          text not null,
  type            text not null,
  symbol          text not null,
  order_lines     text[] not null default '{}',
  rationale       text,
  message         text,
  source          text,
  intent          jsonb not null default '{}',
  version         text,                             -- which exact order this is (ibkr_bridge/orderversion.py)
  decision        text check (decision in ('approve', 'reject')),
  decided_at      timestamptz,
  decided_qty     integer,
  decided_limit   double precision,
  decided_version text,
  read_at         timestamptz,                      -- the server has read this decision
  answered_at     timestamptz                       -- ... and acted on it
);
create index bridge_proposals_new on public.bridge_proposals (owner, created_at desc);
create index bridge_proposals_changed on public.bridge_proposals (owner, updated_at desc);
create index bridge_proposals_unanswered on public.bridge_proposals (owner, decided_at)
  where decision is not null and answered_at is null;

create table public.bridge_reviews (                -- Claude's note on an order
  owner       uuid not null references auth.users on delete cascade,
  proposal_id text not null,
  verdict     text not null,
  note        text,
  reviewed_at timestamptz not null default now(),
  primary key (owner, proposal_id)
);
create index bridge_reviews_new on public.bridge_reviews (owner, reviewed_at desc);

create table public.bridge_requests (               -- a button in the app; the server answers in the same row
  id          uuid primary key default gen_random_uuid(),
  owner       uuid not null default auth.uid() references auth.users on delete cascade,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  kind        text not null check (kind in (
    'ask', 'analyze', 'chain', 'check_trade', 'check_order', 'scan', 'sell_now', 'close_all', 'pause', 'resume',
    'resume_live', 'control', 'ibkr_login')),
  symbol      text not null,
  amount_usd  double precision not null check (amount_usd >= 0),
  note        text,
  image       text check (length(image) < 8000000), -- base64 JPEG attached to a question
  status      text not null default 'pending' check (status in ('pending', 'done', 'error')),
  message     text,
  proposal_id text
);
create index bridge_requests_pending on public.bridge_requests (owner, created_at) where status = 'pending';

-- ------------------------------------------------------------ pages and messages
create table public.bridge_docs (                   -- one JSON page per kind, written by the server
  owner      uuid not null references auth.users on delete cascade,
  kind       text not null check (kind ~ '^[a-z][a-z0-9_]{0,39}$'),
  doc        jsonb not null,
  updated_at timestamptz not null default now(),
  primary key (owner, kind)
);

create table public.trade_notifications (
  id                uuid primary key default gen_random_uuid(),
  user_id           uuid not null references auth.users on delete cascade,
  created_at        timestamptz not null default now(),
  ticker            text not null,
  notification_type text not null,
  kind              text,
  book              text check (book in ('real', 'paper')),
  title             text not null,
  body              text not null,
  subtitle          text,
  priority          text not null default 'normal',
  silent            boolean not null default false,  -- in the inbox, but the phone doesn't ring
  action            jsonb,                           -- buttons on the push and where a tap leads
  is_read           boolean not null default false
);
create index trade_notifications_new on public.trade_notifications (user_id, created_at desc);

create table public.device_tokens (
  token      text primary key,
  user_id    uuid not null default auth.uid() references auth.users on delete cascade,
  platform   text not null default 'ios',
  updated_at timestamptz not null default now()
);
create index device_tokens_user on public.device_tokens (user_id);

create table public.live_activity_tokens (          -- positions followed on the Lock Screen
  owner      uuid not null default auth.uid() references auth.users on delete cascade,
  token      text not null,
  symbol     text not null,
  updated_at timestamptz not null default now(),
  primary key (owner, token)
);

create table public.intel_notes (                   -- news that may change how an idea is judged
  id          uuid primary key default gen_random_uuid(),
  owner       uuid not null references auth.users on delete cascade,
  created_at  timestamptz not null default now(),
  kind        text,
  title       text not null,
  claim       text,
  source      text,
  url         text,
  tickers     text[] not null default '{}',
  assets      text[] not null default '{}',
  direction   text,
  horizon     text,
  confidence  text,
  implication text,
  expires     date,
  verified    boolean not null default false        -- only a note with a source counts
);
create index intel_notes_new on public.intel_notes (owner, created_at desc);

-- ------------------------------------------------------------ what the owner enters in the app
create table public.journal_notes (
  user_id       uuid not null default auth.uid() references auth.users on delete cascade,
  trade_key     text not null,
  note          text,
  grade         text,
  emotion       text,
  tags          text[] not null default '{}',
  followed_plan boolean,
  updated_at    timestamptz not null default now(),
  primary key (user_id, trade_key)
);

create table public.money_settings (
  user_id        uuid primary key default auth.uid() references auth.users on delete cascade,
  sleeve_targets jsonb,                             -- long / swing / income / options / cash -> share of the account
  updated_at     timestamptz not null default now()
);

-- ------------------------------------------------------------ the manual trade log
create table public.trades (
  id               uuid primary key default gen_random_uuid(),
  user_id          uuid not null default auth.uid() references auth.users on delete cascade,
  created_at       timestamptz not null default now(),
  trade_date       date not null,
  entry_time       timestamptz,
  exit_time        timestamptz,
  instrument_type  text not null check (instrument_type in ('option', 'stock', 'crypto')),
  ticker           text not null,
  direction        text not null check (direction in ('CALL', 'PUT', 'LONG', 'SHORT')),
  strike           double precision,
  expiry           date,
  contracts        integer,
  shares           double precision,
  quantity         double precision,
  entry_price      double precision not null,
  exit_price       double precision not null,
  commission       double precision default 0,
  pnl              double precision,
  pnl_percent      double precision,
  outcome          text check (outcome in ('WIN', 'LOSS', 'SCRATCH')),
  market_catalyst  text,
  thesis           text,
  notes            text,
  signal_notes     text,
  emotion_entry    text,
  emotion_exit     text,
  grade            text check (grade in ('A', 'B', 'C', 'D', 'F')),
  spy_price_entry  double precision,
  qqq_price_entry  double precision,
  vix_entry        double precision
);
create index trades_user_date on public.trades (user_id, trade_date desc);

create table public.positions (
  id                     uuid primary key default gen_random_uuid(),
  user_id                uuid not null default auth.uid() references auth.users on delete cascade,
  created_at             timestamptz not null default now(),
  instrument_type        text not null check (instrument_type in ('option', 'stock', 'crypto')),
  ticker                 text not null,
  direction              text not null check (direction in ('CALL', 'PUT', 'LONG', 'SHORT')),
  strike                 double precision,
  expiry                 date,
  contracts              integer,
  shares                 double precision,
  quantity               double precision,
  entry_price            double precision not null,
  entry_date             timestamptz not null,
  commission             double precision default 0,
  current_price          double precision,
  last_updated           timestamptz,
  unrealized_pnl         double precision,
  unrealized_pnl_percent double precision,
  thesis                 text,
  target_price           double precision,
  stop_price             double precision,
  notes                  text,
  status                 text default 'open' check (status in ('open', 'closed')),
  closed_at              timestamptz,
  spy_price_entry        double precision,
  qqq_price_entry        double precision,
  vix_entry              double precision
);
create index positions_user_status on public.positions (user_id, status);

create table public.portfolio_snapshots (
  id                   uuid primary key default gen_random_uuid(),
  user_id              uuid not null default auth.uid() references auth.users on delete cascade,
  snapshot_date        date not null,
  total_value          double precision,
  cash_balance         double precision,
  invested_value       double precision,
  daily_pnl            double precision,
  total_realized_pnl   double precision,
  total_unrealized_pnl double precision,
  unique (user_id, snapshot_date)
);

create table public.daily_stats (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null default auth.uid() references auth.users on delete cascade,
  stat_date   date not null,
  total_pnl   double precision default 0,
  trade_count integer default 0,
  win_count   integer default 0,
  loss_count  integer default 0,
  win_rate    double precision default 0,
  unique (user_id, stat_date)
);

-- ------------------------------------------------------------ the server's records, not read by the app
create table public.audit_events (                  -- every step of every real order
  owner    uuid not null references auth.users on delete cascade,
  event_id bigint not null,                         -- the row number in the server's own order database
  at       timestamptz not null,
  pid      text,
  kind     text not null,
  symbol   text,
  type     text,
  account  text,
  by       text,
  detail   jsonb,
  primary key (owner, event_id, at)
);
create table public.claude_decisions (
  owner   uuid not null references auth.users on delete cascade,
  id      text not null,
  at      timestamptz not null,
  role    text not null,
  symbol  text,
  verdict text,
  view    text,
  price   double precision,
  why     text,
  refs    jsonb,
  usd     double precision,
  conf    double precision,
  primary key (owner, id)
);
create table public.bridge_backups (                -- a daily copy of the server's memory, in parts
  owner      uuid not null references auth.users on delete cascade,
  day        date not null,
  part       integer not null check (part >= 0),
  parts      integer not null check (parts between 1 and 64),
  data       text not null,
  sha256     text not null,
  created_at timestamptz not null default now(),
  primary key (owner, day, part)
);

-- ------------------------------------------------------------ which rows: only the owner's own
do $$
declare t text; c text;
begin
  for t, c in
    select k.relname, a.attname from pg_class k
      join pg_attribute a on a.attrelid = k.oid and a.attname in ('owner', 'user_id')
     where k.relnamespace = 'public'::regnamespace and k.relkind = 'r'
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('create policy "own rows" on public.%I to authenticated using ((select auth.uid()) = %I)'
                   ' with check ((select auth.uid()) = %I)', t, c, c);
  end loop;
end $$;

-- ------------------------------------------------------------ which actions: nothing is open unless it is listed here
revoke all on all tables in schema public from anon, authenticated, service_role;

grant select on public.bridge_proposals, public.bridge_reviews, public.bridge_docs to authenticated;
-- an order is decided with decide_proposal; a request's answer comes from the server
grant select, insert (kind, symbol, amount_usd, note, image) on public.bridge_requests to authenticated;
grant select, update (is_read) on public.trade_notifications to authenticated;
grant select, insert, update, delete on
  public.device_tokens, public.live_activity_tokens, public.journal_notes, public.money_settings,
  public.trades, public.positions, public.portfolio_snapshots, public.daily_stats to authenticated;

-- the push function
grant select, delete on public.device_tokens to service_role;
grant select on public.trade_notifications to service_role;

-- the open app refreshes its inbox when a row arrives
alter publication supabase_realtime add table public.trade_notifications;

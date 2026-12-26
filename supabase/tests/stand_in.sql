-- The database image alone has no Realtime service, which creates realtime.send in a real project.
-- This one keeps what was sent, so a test can read it.
create table realtime.sent (payload jsonb, event text, topic text, private boolean);
create function realtime.send(payload jsonb, event text, topic text, private boolean default true) returns void
  language sql security definer set search_path to '' as
  $$ insert into realtime.sent values (payload, event, topic, private) $$;
grant usage on schema realtime to postgres;
grant select on realtime.sent to postgres;

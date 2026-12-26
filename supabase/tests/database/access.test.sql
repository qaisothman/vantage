-- Who can touch which table. Run with tools/db_test.sh, or `supabase test db` on a local stack.
begin;
create extension if not exists pgtap with schema extensions;
set search_path to public, extensions;
select no_plan();
-- both forms: auth.uid() of the plain database image reads the older one
create function pg_temp.sign_in(who text) returns void language sql as $$
  select set_config('request.jwt.claims', json_build_object('sub', '00000000-0000-0000-0000-00000000000' || who)::text, true),
         set_config('request.jwt.claim.sub', '00000000-0000-0000-0000-00000000000' || who, true) $$;

insert into auth.users (id, email) values
  ('00000000-0000-0000-0000-00000000000a', 'owner@example.com'),
  ('00000000-0000-0000-0000-00000000000b', 'stranger@example.com');
insert into bridge_proposals (id, owner, created_at, expires_at, status, type, symbol)
  values ('p1', '00000000-0000-0000-0000-00000000000a', now(), now() + interval '1 hour', 'proposed', 'stock_buy', 'MSFT');
insert into trade_notifications (user_id, ticker, notification_type, title, body)
  values ('00000000-0000-0000-0000-00000000000a', 'MSFT', 'bridge_alert', 'Title', 'Body');
insert into bridge_docs (owner, kind, doc) values ('00000000-0000-0000-0000-00000000000a', 'account', '{}');
insert into audit_events (owner, event_id, at, kind) values ('00000000-0000-0000-0000-00000000000a', 1, now(), 'submitted');

-- every table
select is((select count(*) from pg_class where relnamespace = 'public'::regnamespace and relkind = 'r' and not relrowsecurity),
          0::bigint, 'row level security is on for every table');
select is((select count(*) from information_schema.role_table_grants
           where table_schema in ('public', 'private') and grantee in ('anon', 'PUBLIC') and table_name not like 'pg_%'),
          0::bigint, 'without a sign-in no table is open');
select is((select count(*) from information_schema.column_privileges
           where table_schema in ('public', 'private') and grantee in ('anon', 'PUBLIC') and table_name not like 'pg_%'),
          0::bigint, 'and no column');
select is((select string_agg(distinct table_name, ',' order by table_name) from information_schema.role_table_grants
           where table_schema = 'public' and grantee = 'service_role'),
          'device_tokens,trade_notifications', 'the push function reaches two tables');
select ok(not has_schema_privilege(r, 'private', 'usage'), r || ' cannot open the schema with the keys')
  from unnest(array['anon', 'authenticated', 'service_role']) r;

-- the owner, signed in
select pg_temp.sign_in('a');
set local role authenticated;
select is((select count(*) from bridge_proposals), 1::bigint, 'the owner sees the order');
select throws_ok($$update bridge_proposals set status = 'filled'$$, '42501', null, 'but cannot change it directly');
select throws_ok($$insert into bridge_proposals (id, owner, created_at, expires_at, status, type, symbol)
                   values ('p2', auth.uid(), now(), now(), 'approved', 'stock_buy', 'X')$$, '42501', null, 'or add one');
select throws_ok($$delete from bridge_proposals$$, '42501', null, 'or delete one');
select lives_ok($$insert into bridge_requests (kind, symbol, amount_usd, note) values ('sell_now', 'MSFT', 1, null)$$, 'a button writes a request');
select is((select status || ' ' || owner::text from bridge_requests), 'pending 00000000-0000-0000-0000-00000000000a',
          'it waits, in the owner''s name');
select throws_ok($$insert into bridge_requests (kind, symbol, amount_usd, status) values ('sell_now', 'MSFT', 1, 'done')$$, '42501', null,
                 'the app cannot write the answer');
select throws_ok($$insert into bridge_requests (kind, symbol, amount_usd) values ('transfer', 'MSFT', 1)$$, '23514', null,
                 'an unknown button is refused');
select lives_ok($$update trade_notifications set is_read = true$$, 'a message can be marked as read');
select throws_ok($$update trade_notifications set title = 'x'$$, '42501', null, 'but not rewritten');
select throws_ok($$select * from audit_events$$, '42501', null, 'the audit is not in the app');
select lives_ok($$insert into money_settings (user_id, sleeve_targets) values (auth.uid(), '{"cash": 1}')
                  on conflict (user_id) do update set sleeve_targets = excluded.sleeve_targets$$, 'the settings can be written');
select throws_ok($$insert into journal_notes (user_id, trade_key) values ('00000000-0000-0000-0000-00000000000b', 't')$$, '42501', null,
                 'nothing can be written in another name');

-- another account
select pg_temp.sign_in('b');
select is((select count(*) from bridge_proposals) + (select count(*) from bridge_docs) + (select count(*) from bridge_requests)
          + (select count(*) from trade_notifications) + (select count(*) from money_settings),
          0::bigint, 'another account sees nothing');

-- no sign-in
set local role anon;
select throws_ok($$select * from bridge_proposals$$, '42501', null, 'without a sign-in the order is closed');
select throws_ok($$select * from bridge_docs$$, '42501', null, 'and so are the pages');

reset role;
select * from finish();
rollback;

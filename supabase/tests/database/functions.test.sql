-- Who may call which function. What the functions do is tested through the server's own client (test_database.py).
begin;
create extension if not exists pgtap with schema extensions;
set search_path to public, extensions;
select no_plan();

create temp table f as select p.oid, p.proname::text as name, n.nspname::text as schema, p.prosecdef, p.proconfig
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname in ('public', 'private');

select is((select string_agg(name, ',' order by name) from f where has_function_privilege('authenticated', oid, 'execute')),
          'decide_proposal,widget_key_set', 'a signed-in account can answer an order and register its widgets');
select is((select count(*) from f where name in ('decide_proposal', 'widget_key_set') and has_function_privilege('anon', oid, 'execute')),
          0::bigint, 'nobody else can');
select is((select count(*) from f where has_function_privilege('service_role', oid, 'execute')), 0::bigint, 'the edge functions have none');
select is((select count(*) from f where schema = 'private' and (has_function_privilege('anon', oid, 'execute')
             or has_function_privilege('authenticated', oid, 'execute') or has_function_privilege('service_role', oid, 'execute'))),
          0::bigint, 'the private functions are private');
select is((select count(*) from f where prosecdef and not coalesce(proconfig @> array['search_path=""'], false)),
          0::bigint, 'each one looks names up in no schema but the one it says');
select is((select count(*) from f join pg_proc p on p.oid = f.oid where schema = 'public'
             and p.prosrc !~ 'private\.(owner_of\(p_secret\)|widget_owner\(p_key\))|auth\.uid\(\)'),
          0::bigint, 'each public one asks who is calling');

-- a wrong secret, a wrong key, no sign-in
set local role anon;
select throws_ok($$select bridge_decisions('wrong')$$, '28000', null, 'a wrong secret reads no answer');
select throws_ok($$select bridge_sync('wrong', '[]')$$, '28000', null, 'and writes no order');
select throws_ok($$select bridge_decisions(null)$$, '28000', null, 'nor does an empty one');
select throws_ok($$select widget_summary('wrong')$$, '28000', null, 'a wrong widget key shows nothing');
select throws_ok($$select decide_proposal('x', 'approve')$$, '42501', null, 'without a sign-in there is no approval');
set local role authenticated;
select throws_ok($$select decide_proposal('x', 'approve')$$, '28000', null, 'nor with a sign-in that names no account');

reset role;
select throws_ok($$select private.set_bridge_secret('nobody@example.com', repeat('s', 40))$$, 'P0001',
                 'no account with this email: create it under Authentication > Users first', 'the secret needs an account');
insert into auth.users (id, email) values ('00000000-0000-0000-0000-0000000000f1', 'wrong@example.com'), ('00000000-0000-0000-0000-0000000000f2', 'right@example.com');
select private.set_bridge_secret('wrong@example.com', repeat('c', 40));
select private.set_bridge_secret('right@example.com', repeat('c', 40));
select is((select array_agg(owner::text) from private.bridge_owner), array['00000000-0000-0000-0000-0000000000f2'],
          'a corrected address replaces the first one, with the same secret');
select * from finish();
rollback;

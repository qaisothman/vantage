-- The calls of the server, the app and the widgets.
--
--   bridge_* / intel_*                                          the server, with the bridge secret
--   decide_proposal, widget_key_set                             the app, with the owner's sign-in
--   widget_summary, widget_skip                                 a widget, with the read key of its phone
--
-- They run with the rights of their owner because the callers have none on the tables. So each one first turns the secret,
-- the sign-in or the key into an owner, and touches only that owner's rows. Execute rights are listed at the end.

-- ------------------------------------------------------------ who is calling
create function private.owner_of(p_secret text) returns uuid
  language plpgsql stable security definer set search_path to '' as $$
declare v uuid;
begin
  select owner into v from private.bridge_owner where secret_hash = sha256(convert_to(p_secret, 'UTF8'));
  if v is null then raise exception 'bridge: bad secret' using errcode = '28000'; end if;
  return v;
end $$;

create function private.widget_owner(p_key text) returns uuid
  language plpgsql stable security definer set search_path to '' as $$
declare v uuid;
begin
  select owner into v from private.widget_keys where key_hash = sha256(convert_to(p_key, 'UTF8'));
  if v is null then raise exception 'widget: bad key' using errcode = '28000'; end if;
  return v;
end $$;

-- Setup: which account the server works for. Again with a new secret or another account, and the old one stops working.
create function private.set_bridge_secret(p_email text, p_secret text) returns text
  language plpgsql security definer set search_path to '' as $$
declare v uuid;
begin
  if length(p_secret) < 32 then raise exception 'the bridge secret is too short'; end if;
  select id into v from auth.users where lower(email) = lower(p_email);
  if v is null then raise exception 'no account with this email: create it under Authentication > Users first'; end if;
  delete from private.bridge_owner where owner <> v;       -- a corrected e-mail address: the server works for one account
  insert into private.bridge_owner (owner, secret_hash) values (v, sha256(convert_to(p_secret, 'UTF8')))
    on conflict (owner) do update set secret_hash = excluded.secret_hash, created_at = now();
  return 'ok';
end $$;

-- ------------------------------------------------------------ orders
-- The owner's answer. The last one counts until the server has acted on it. An approval is for one exact order: the app
-- sends the version that was on the screen, any other is refused here and again on the server, which has the last word.
create function private.decide(p_owner uuid, p_id text, p_decision text, p_qty integer, p_limit double precision, p_version text)
  returns void language plpgsql security definer set search_path to '' as $$
declare o public.bridge_proposals;
begin
  if p_decision is null or p_decision not in ('approve', 'reject') then
    raise exception 'unknown answer %', p_decision using errcode = '22023';
  end if;
  select * into o from public.bridge_proposals where id = p_id and owner = p_owner for update;
  if not found then raise exception 'no such order' using errcode = 'P0002'; end if;
  if p_decision = 'reject' and o.status not in ('proposed', 'approved', 'submitted')
     or p_decision = 'approve' and o.status <> 'proposed' then
    raise exception 'This order is already %.', o.status using errcode = 'P0001';
  end if;
  if p_decision = 'approve' then
    if o.expires_at <= now() then raise exception 'This order has expired.' using errcode = 'P0001'; end if;
    if p_version is null then raise exception 'Open Orders and look at this order first.' using errcode = 'P0001'; end if;
    if p_version is distinct from o.version then
      raise exception 'This order changed after you opened it. Look at it again.' using errcode = 'P0001';
    end if;
  end if;
  update public.bridge_proposals
     set decision = p_decision, decided_at = clock_timestamp(), decided_qty = p_qty, decided_limit = p_limit,
         decided_version = p_version, read_at = null, answered_at = null, updated_at = now()
   where id = p_id;
end $$;

create function public.decide_proposal(p_id text, p_decision text, p_qty integer default null,
                                       p_limit double precision default null, p_version text default null) returns void
  language plpgsql security definer set search_path to '' as $$
begin
  if auth.uid() is null then raise exception 'not signed in' using errcode = '28000'; end if;
  perform private.decide(auth.uid(), p_id, p_decision, p_qty, p_limit, p_version);
end $$;

create function public.bridge_decisions(p_secret text) returns jsonb
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret); v_out jsonb;
begin
  with waiting as (
    update public.bridge_proposals set read_at = clock_timestamp()
     where owner = v_owner and decision is not null and answered_at is null
    returning id, decision, decided_at, decided_qty, decided_limit, decided_version)
  select jsonb_agg(to_jsonb(waiting) order by decided_at) into v_out from waiting;
  return coalesce(v_out, '[]'::jsonb);
end $$;

-- What the server did with the answer. An order that still waits can be answered again; one that wasn't sent rings.
-- A new answer that came in after bridge_decisions has no read_at: it stays, and the server gets it next time.
create function public.bridge_ack(p_secret text, p_id text, p_status text, p_message text) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret); v_symbol text;
begin
  update public.bridge_proposals
     set status = p_status, message = p_message, answered_at = read_at, updated_at = now(),
         decision = case when p_status = 'proposed' and read_at is not null then null else decision end
   where id = p_id and owner = v_owner
  returning symbol into v_symbol;
  if found and p_message like 'NOT SENT%' then
    insert into public.trade_notifications (user_id, ticker, notification_type, title, body, priority, book, action)
    values (v_owner, v_symbol, 'bridge_proposal', v_symbol || ' order not sent', left(p_message, 4000), 'high', 'real',
            jsonb_build_object('category', 'ORDERS'));
  end if;
end $$;


-- The server's orders into the app. New real orders ring once; one alone can be answered from the push itself.
create function public.bridge_sync(p_secret text, p_rows jsonb)
 returns jsonb
 language plpgsql
 security definer
 set search_path to ''
as $function$
DECLARE
  v_owner uuid := private.owner_of(p_secret);
  r jsonb;
  v_new int := 0;
  v_new_closes int := 0;
  v_syms text[] := '{}';
  v_close_syms text[] := '{}';
  v_ids text[] := '{}';
  v_one jsonb;
  v_existed boolean;
  v_recent boolean;
  v_title text;
  v_body text := 'Open Vantage → Orders → Real.';
  v_action jsonb := jsonb_build_object('category', 'ORDERS');
BEGIN
  FOR r IN SELECT * FROM jsonb_array_elements(coalesce(p_rows, '[]'::jsonb)) LOOP
    v_existed := EXISTS (SELECT 1 FROM public.bridge_proposals WHERE id = r->>'id');
    INSERT INTO public.bridge_proposals AS b
      (id, owner, created_at, expires_at, status, type, symbol, order_lines, rationale, message, source, intent, version, updated_at)
    VALUES (r->>'id', v_owner, (r->>'created_at')::timestamptz, (r->>'expires_at')::timestamptz, r->>'status',
            r->>'type', r->>'symbol',
            coalesce(ARRAY(SELECT jsonb_array_elements_text(r->'order_lines')), '{}'),
            r->>'rationale', r->>'message', r->>'source', coalesce(r->'intent', '{}'::jsonb), r->>'version', now())
    ON CONFLICT (id) DO UPDATE SET
      status = EXCLUDED.status, expires_at = EXCLUDED.expires_at, order_lines = EXCLUDED.order_lines,
      rationale = EXCLUDED.rationale, message = EXCLUDED.message, intent = EXCLUDED.intent, version = EXCLUDED.version,
      updated_at = now()
    WHERE b.owner = v_owner;
    IF NOT v_existed AND r->>'status' = 'proposed' AND r->'intent'->>'account' = 'live'
       AND coalesce((r->'intent'->'meta'->>'desk_pending')::boolean, false) = false
       AND (r->'quiet') IS DISTINCT FROM 'true'::jsonb THEN
      v_ids := v_ids || (r->>'id');
      v_one := r;
      IF r->>'type' IN ('option_close', 'put_spread_close', 'stock_sell', 'debit_spread_close', 'stock_cover') THEN
        v_new_closes := v_new_closes + 1;
        IF NOT (r->>'symbol' = ANY(v_close_syms)) THEN v_close_syms := v_close_syms || (r->>'symbol'); END IF;
      ELSE
        v_new := v_new + 1;
        IF NOT (r->>'symbol' = ANY(v_syms)) THEN v_syms := v_syms || (r->>'symbol'); END IF;
      END IF;
    END IF;
  END LOOP;
  IF v_new + v_new_closes > 0 THEN
    v_recent := EXISTS (SELECT 1 FROM public.trade_notifications WHERE user_id = v_owner
                        AND notification_type = 'bridge_proposal' AND NOT silent AND created_at > now() - interval '20 minutes');
    v_title := 'Real: ' || concat_ws(' + ',
              CASE WHEN v_new_closes > 0 THEN 'close ' || array_to_string(v_close_syms[1:3], ', ')
                   || CASE WHEN cardinality(v_close_syms) > 3 THEN ' +' || (cardinality(v_close_syms) - 3) ELSE '' END || ' to review' END,
              CASE WHEN v_new > 0 THEN v_new || ' order' || CASE WHEN v_new > 1 THEN 's' ELSE '' END || ' to approve ('
                   || array_to_string(v_syms[1:4], ', ') || CASE WHEN cardinality(v_syms) > 4 THEN '…' ELSE '' END || ')' END);
    IF cardinality(v_ids) = 1 THEN
      -- one order: the push itself can approve / skip it (press and hold the notification)
      v_body := coalesce(nullif(array_to_string(ARRAY(SELECT jsonb_array_elements_text(v_one->'order_lines')), ' · '), ''), v_body)
                || E'\nPress and hold to approve or skip.';
      v_action := jsonb_build_object('category', 'ORDER', 'id', v_one->>'id', 'symbol', v_one->>'symbol',
                                     'version', v_one->>'version',
                                     'close', v_new_closes = 1);
    END IF;
    INSERT INTO public.trade_notifications (user_id, ticker, notification_type, title, body, priority, book, silent, action)
    VALUES (v_owner, coalesce(CASE WHEN cardinality(v_ids) = 1 THEN v_one->>'symbol' END, 'ORDERS'), 'bridge_proposal',
            v_title, left(v_body, 4000), 'high', 'real', v_new_closes = 0 AND v_recent, v_action);
  END IF;
  RETURN jsonb_build_object('synced', jsonb_array_length(coalesce(p_rows, '[]'::jsonb)), 'new', v_new, 'new_closes', v_new_closes);
END $function$;

create function public.bridge_review_save(p_secret text, p_id text, p_verdict text, p_note text) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.bridge_reviews (owner, proposal_id, verdict, note) values (v_owner, p_id, p_verdict, p_note)
    on conflict (owner, proposal_id) do update set verdict = excluded.verdict, note = excluded.note, reviewed_at = now();
end $$;

-- ------------------------------------------------------------ buttons in the app
create function public.bridge_requests_pending(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_agg(jsonb_build_object('id', id, 'kind', kind, 'symbol', symbol, 'amount_usd', amount_usd,
                                                       'note', note, 'created_at', created_at, 'has_image', image is not null)
                                    order by created_at)
                   from public.bridge_requests where owner = v_owner and status = 'pending'), '[]'::jsonb);
end $$;

create function public.bridge_request_image(p_secret text, p_id uuid) returns text
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return (select image from public.bridge_requests where id = p_id and owner = v_owner);
end $$;

-- The picture is dropped with the answer: it was needed once, and it is by far the largest part of the row.
create function public.bridge_request_done(p_secret text, p_id uuid, p_status text, p_message text, p_proposal_id text default null)
  returns void language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  update public.bridge_requests set status = p_status, message = p_message, proposal_id = p_proposal_id, image = null, updated_at = now()
   where id = p_id and owner = v_owner;
end $$;

-- ------------------------------------------------------------ pages and messages
create function public.bridge_publish(p_secret text, p_kind text, p_doc jsonb) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.bridge_docs (owner, kind, doc) values (v_owner, p_kind, p_doc)
    on conflict (owner, kind) do update set doc = excluded.doc, updated_at = now();
end $$;

create function public.bridge_docs_get(p_secret text, p_kinds text[]) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_object_agg(kind, doc) from public.bridge_docs where owner = v_owner and kind = any (p_kinds)), '{}'::jsonb);
end $$;

create function public.bridge_docs_ages(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_object_agg(kind, updated_at) from public.bridge_docs where owner = v_owner), '{}'::jsonb);
end $$;

-- Everything about paper money stays in the inbox without ringing, unless the server says otherwise.
create function public.bridge_alert(p_secret text, p_title text, p_body text, p_ticker text default 'MARKET', p_priority text default 'high',
                                    p_kind text default null, p_book text default null, p_silent boolean default null,
                                    p_action jsonb default null) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.trade_notifications (user_id, ticker, notification_type, kind, book, title, body, priority, silent, action)
  values (v_owner, p_ticker, 'bridge_alert', p_kind, p_book, p_title, p_body, p_priority,
          coalesce(p_silent, p_book is not distinct from 'paper'), p_action);
end $$;

create function public.bridge_live_activity_tokens(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_agg(jsonb_build_object('token', token, 'symbol', symbol) order by updated_at)
                   from public.live_activity_tokens where owner = v_owner), '[]'::jsonb);
end $$;

create function public.bridge_live_activity_drop(p_secret text, p_token text) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  delete from public.live_activity_tokens where owner = v_owner and token = p_token;
end $$;

-- ------------------------------------------------------------ news notes, watchlist, whole money
create function public.intel_recent(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_agg(to_jsonb(n) - 'owner' order by n.created_at desc) from public.intel_notes n
                    where owner = v_owner and created_at > now() - interval '10 days' and coalesce(expires >= current_date, true)),
                  '[]'::jsonb);
end $$;

-- A note counts for the judgement of an idea only when it names its source.
create function public.intel_add(p_secret text, p_note jsonb) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.intel_notes (owner, kind, title, claim, source, url, tickers, assets, direction, horizon, confidence, implication,
                                  expires, verified)
  select v_owner, n.kind, n.title, n.claim, n.source, n.url, coalesce(n.tickers, '{}'), coalesce(n.assets, '{}'), n.direction, n.horizon,
         n.confidence, n.implication, case when p_note->>'expires' ~ '^\d{4}-\d\d-\d\d$' then (p_note->>'expires')::date end,
         coalesce(n.source, '') <> '' and coalesce(n.url, '') like 'https://%'
    from jsonb_populate_record(null::public.intel_notes, p_note - 'expires' - 'verified' - 'id' - 'created_at') n;
end $$;

-- The split saved in the app, as shares of the account.
create function public.bridge_sleeve_targets(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return (select sleeve_targets from public.money_settings where user_id = v_owner);
end $$;

-- The split the owner confirmed in a chat, in percent. Stored as shares, as the app does.
create function public.bridge_sleeve_targets_set(p_secret text, p_targets jsonb) returns jsonb
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret); v jsonb;
begin
  select jsonb_object_agg(key, round(value::numeric / 100, 4)) into v from jsonb_each_text(p_targets);
  insert into public.money_settings (user_id, sleeve_targets) values (v_owner, v)
    on conflict (user_id) do update set sleeve_targets = excluded.sleeve_targets, updated_at = now();
  return v;
end $$;

-- ------------------------------------------------------------ records
create function public.bridge_audit_add(p_secret text, p_rows jsonb) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.audit_events (owner, event_id, at, pid, kind, symbol, type, account, by, detail)
  select v_owner, (r->>'rowid')::bigint, (r->>'at')::timestamptz, r->>'pid', r->>'kind', r->>'symbol', r->>'type', r->>'account', r->>'by', r->'detail'
    from jsonb_array_elements(p_rows) r
  on conflict do nothing;
end $$;

create function public.bridge_claude_decisions_add(p_secret text, p_rows jsonb) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  insert into public.claude_decisions (owner, id, at, role, symbol, verdict, view, price, why, refs, usd, conf)
  select v_owner, d.id, d.at, d.role, d.symbol, d.verdict, d.view, d.price, d.why, d.refs, d.usd, d.conf
    from jsonb_populate_recordset(null::public.claude_decisions, p_rows) d
  on conflict do nothing;
end $$;

-- The last seven days are kept. The first part of a day also clears old messages and answered requests.
create function public.bridge_backup_put(p_secret text, p_day date, p_part integer, p_parts integer, p_data text, p_sha text) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  if p_part = 0 then
    delete from public.bridge_backups where owner = v_owner and (day <= p_day - 7 or day = p_day);
    delete from public.trade_notifications where user_id = v_owner and created_at < now() - interval '90 days';
    delete from public.bridge_requests where owner = v_owner and status <> 'pending' and created_at < now() - interval '90 days';
  end if;
  insert into public.bridge_backups (owner, day, part, parts, data, sha256) values (v_owner, p_day, p_part, p_parts, p_data, p_sha)
    on conflict (owner, day, part) do update set parts = excluded.parts, data = excluded.data, sha256 = excluded.sha256, created_at = now();
end $$;

create function public.bridge_backup_list(p_secret text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return coalesce((select jsonb_agg(d order by d->>'day' desc) from (
                     select jsonb_build_object('day', day, 'parts', max(parts), 'stored', count(*), 'sha256', max(sha256), 'at', max(created_at)) d
                       from public.bridge_backups where owner = v_owner group by day) x), '[]'::jsonb);
end $$;

create function public.bridge_backup_get(p_secret text, p_day date, p_part integer) returns text
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.owner_of(p_secret);
begin
  return (select data from public.bridge_backups where owner = v_owner and day = p_day and part = p_part);
end $$;

-- ------------------------------------------------------------ widgets
-- The app makes a random key and gives it to its widgets: they show a summary and can skip an order, nothing else.
create function public.widget_key_set(p_key text) returns boolean
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := auth.uid();
begin
  if v_owner is null then raise exception 'not signed in' using errcode = '28000'; end if;
  if length(p_key) < 32 then raise exception 'the widget key is too short'; end if;
  insert into private.widget_keys (key_hash, owner) values (sha256(convert_to(p_key, 'UTF8')), v_owner) on conflict do nothing;
  delete from private.widget_keys where owner = v_owner and key_hash not in (
    select key_hash from private.widget_keys where owner = v_owner order by created_at desc limit 10);
  return true;
end $$;

create function public.widget_summary(p_key text) returns jsonb
  language plpgsql stable security definer set search_path to '' as $$
declare v_owner uuid := private.widget_owner(p_key); d jsonb; v_orders jsonb; v_waiting integer;
begin
  select doc into d from public.bridge_docs where owner = v_owner and kind = 'widget';
  with w as (
    select id, symbol, order_lines[1] as line, created_at from public.bridge_proposals
     where owner = v_owner and status = 'proposed' and decision is null and expires_at > now() and intent->>'account' = 'live'
       and not coalesce((intent->'meta'->>'desk_pending')::boolean, false))
  select count(*), (select jsonb_agg(jsonb_build_object('id', id, 'symbol', symbol, 'line', line))
                      from (select * from w order by created_at desc limit 3) x)
    into v_waiting, v_orders from w;
  return jsonb_build_object('asOf', d->'asOf', 'state', d->'state', 'netLiq', d->'netLiq', 'dayPnl', d->'dayPnl',
    'session', case when (d->'session'->>'open')::boolean then 'regular' else 'closed' end,
    'todo', jsonb_build_object('action', d->'action', 'session', d->'session'),
    'waiting', v_waiting, 'orders', coalesce(v_orders, '[]'::jsonb));
end $$;

-- Only an order that still waits: a widget can't cancel one that is already at the broker.
create function public.widget_skip(p_key text, p_id text) returns void
  language plpgsql security definer set search_path to '' as $$
declare v_owner uuid := private.widget_owner(p_key);
begin
  if not exists (select from public.bridge_proposals where id = p_id and owner = v_owner and status = 'proposed') then
    raise exception 'This order does not wait for an answer.' using errcode = 'P0001';
  end if;
  perform private.decide(v_owner, p_id, 'reject', null, null, null);
end $$;

-- ------------------------------------------------------------ a tap wakes the server
-- An empty message on a public channel (ibkr_bridge/wake.py): the server then reads what is new with its secret. If it
-- can't be sent, the tap is still saved and the server finds it at its next look.
create function private.wake() returns trigger
  language plpgsql security definer set search_path to '' as $$
begin
  begin
    perform realtime.send('{}'::jsonb, 'wake', 'vantage-wake', false);
  exception when others then
    raise warning 'wake not sent: %', sqlerrm;
  end;
  return null;
end $$;
create trigger wake after insert on public.bridge_requests for each row execute function private.wake();
create trigger wake after update of decided_at on public.bridge_proposals for each row
  when (new.decision is not null and new.decided_at is distinct from old.decided_at) execute function private.wake();

-- ------------------------------------------------------------ who may call what
do $$
declare f regprocedure; n text; to_whom text;
begin
  for f, n in select oid::regprocedure, proname from pg_proc where pronamespace in ('public'::regnamespace, 'private'::regnamespace)
              and proname in (select unnest(array['owner_of', 'widget_owner', 'set_bridge_secret', 'decide', 'wake', 'decide_proposal',
                'widget_key_set', 'widget_summary', 'widget_skip', 'intel_recent', 'intel_add'])) or pronamespace = 'public'::regnamespace
              and proname ~ '^bridge_'
  loop
    execute format('revoke all on function %s from public, anon, authenticated, service_role', f);
    to_whom := case when n in ('owner_of', 'widget_owner', 'set_bridge_secret', 'decide', 'wake') then null
                    when n in ('decide_proposal', 'widget_key_set') then 'authenticated'
                    else 'anon' end;                                                    -- the secret or the key is the login
    if to_whom is not null then execute format('grant execute on function %s to %s', f, to_whom); end if;
  end loop;
end $$;

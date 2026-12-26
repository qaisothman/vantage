-- A new message rings the phone: the database calls the function `push-notification` with the row's id.
--
-- The project's address and secret key are in Vault (setup puts them there), so they are in no file and no migration.
-- Without them nothing is sent, and the message is still in the inbox. While a request waits, pg_net keeps its headers in
-- net.http_request_queue; the Data API doesn't serve that schema.
create extension if not exists pg_net with schema extensions;

create function private.push() returns trigger
  language plpgsql security definer set search_path to '' as $$
declare v_url text; v_key text;
begin
  if exists (select from public.trade_notifications where user_id = new.user_id and id <> new.id and title = new.title and ticker = new.ticker
             and not silent and created_at > now() - interval '10 minutes') then
    return null;                                     -- the same message rang just now
  end if;
  select max(decrypted_secret) filter (where name = 'project_url'), max(decrypted_secret) filter (where name = 'secret_key')
    into v_url, v_key from vault.decrypted_secrets where name in ('project_url', 'secret_key');
  if v_url is not null and v_key is not null then
    perform net.http_post(url := v_url || '/functions/v1/push-notification', body := jsonb_build_object('id', new.id),
                          headers := jsonb_build_object('Content-Type', 'application/json', 'apikey', v_key), timeout_milliseconds := 10000);
  end if;
  return null;
exception when others then                           -- a message is never lost because the push failed
  raise warning 'push not sent: %', sqlerrm;
  return null;
end $$;
revoke all on function private.push() from public, anon, authenticated, service_role;

create trigger push after insert on public.trade_notifications for each row when (not new.silent) execute function private.push();

-- Setup: stores the address and the key, or replaces them.
create function private.set_push(p_url text, p_key text) returns text
  language plpgsql security definer set search_path to '' as $$
declare r record; v_id uuid;
begin
  if p_key not like 'sb\_secret\_%' then raise exception 'this is not a secret key (sb_secret_...)'; end if;
  for r in select * from (values ('project_url', rtrim(p_url, '/')), ('secret_key', p_key)) x (name, value) loop
    select id into v_id from vault.secrets where name = r.name;
    if found then perform vault.update_secret(v_id, r.value); else perform vault.create_secret(r.value, r.name); end if;
  end loop;
  return 'ok';
end $$;
revoke all on function private.set_push(text, text) from public, anon, authenticated, service_role;

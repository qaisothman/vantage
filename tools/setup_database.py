#!/usr/bin/env python3
"""Sets up your Supabase project: tables, functions, push, and the server's secret. Then tries every access rule from outside.

Before you run it, on supabase.com: create a project, add your own user (Authentication > Users > Add user) and switch off
"Allow new users to sign up" (Authentication > Sign In / Providers). On this machine: Supabase CLI 3 and `supabase login`.

  python3 tools/setup_database.py          asks what it needs. Run it again any time: it changes only what is missing, and the
                                           server keeps its secret.
  python3 tools/setup_database.py check    only tries the access rules
"""
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ibkr_bridge.config import home  # noqa: E402

TABLES = ROOT / "supabase" / "migrations" / "20261225000100_tables.sql"


def http(method: str, url: str, key: str, body: dict | None = None) -> tuple[int, str]:
    """-> (HTTP status, text). Every key goes in the `apikey` header."""
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"apikey": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, str(getattr(e, "reason", e))


# ---------------------------------------------------------------- the access rules, tried from outside
def tables() -> list[str]:
    return re.findall(r"create table public\.(\w+)", TABLES.read_text())


def check_data(rest: str, key: str, secret: str, http=http) -> list[tuple[str, bool, str]]:
    """What the publishable key opens. It is in every copy of the app, so alone it must open nothing."""
    out = []
    codes = {t: http("GET", f"{rest}/{t}?limit=1", key)[0] for t in tables()}
    open_ = [t for t, c in codes.items() if c not in (401, 403)]
    out.append(("The tables are closed without a login", not open_, ", ".join(f"{t} answered {codes[t]}" for t in open_)))
    code, _ = http("POST", f"{rest}/rpc/decide_proposal", key, {"p_id": "x", "p_decision": "approve"})
    out.append(("Nobody can approve an order without a login", code in (401, 403, 404), f"answered {code}"))
    code, text = http("POST", f"{rest}/rpc/bridge_decisions", key, {"p_secret": "x" * 40})
    out.append(("A wrong server secret is refused", 400 <= code < 500 and "PGRST" not in text, f"answered {code} {text[:120]}"))
    code, text = http("POST", f"{rest}/rpc/bridge_decisions", key, {"p_secret": secret})
    out.append(("The server's own secret works", code == 200, f"answered {code} {text[:120]}"))
    return out


def check_services(url: str, key: str, secret: str, http=http) -> list[tuple[str, bool, str]]:
    out = []
    code, text = http("GET", f"{url}/auth/v1/settings", key)
    closed = code == 200 and json.loads(text).get("disable_signup") is True
    out.append(("Nobody else can sign up", closed,
                "switch off 'Allow new users to sign up' (Authentication > Sign In / Providers)" if code == 200 else f"answered {code}"))
    code, _ = http("POST", f"{url}/functions/v1/push-notification", key, {"id": "x"})
    out.append(("Only the database can ring the phone", code == 401, f"answered {code}"))
    code, _ = http("POST", f"{url}/functions/v1/live-activity", key, {"secret": "x" * 40, "updates": []})
    out.append(("Only the server can change the Lock Screen", code == 401, f"answered {code}"))
    return out


def check(remote: dict) -> bool:
    url, key, secret = (remote[k] for k in ("supabase_url", "publishable_key", "bridge_secret"))
    rows = check_data(f"{url}/rest/v1", key, secret) + check_services(url, key, secret)
    for name, ok, why in rows:
        print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f": {why}"))
    return all(ok for _, ok, _ in rows)


# ---------------------------------------------------------------- the setup
def supabase(*args: str, ref: str) -> None:
    r = subprocess.run(["supabase", *args, "--yes", f"--remote={ref}"], cwd=ROOT)
    if r.returncode:
        raise SystemExit(f"This step failed: supabase {' '.join(args[:2])}. Nothing after it was done. Fix it and run this again.")


def private_file(folder: str, name: str, text: str) -> str:
    p = Path(folder) / name                      # the folder is new and open to this user only
    p.write_text(text)
    return str(p)


def literal(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def ask(question: str, pattern: str, hidden: bool = False, optional: bool = False) -> str:
    while True:
        a = (getpass.getpass if hidden else input)(question + ": ").strip()
        if (optional and not a) or re.fullmatch(pattern, a):
            return a
        print("  That doesn't look right. Try again.")


def save_private(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".new")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, path)


def setup(remote_file: Path) -> dict:
    try:
        version = subprocess.run(["supabase", "--version"], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        version = "none"
    if not re.match(r"v?3\.", version):
        raise SystemExit(f"This needs Supabase CLI 3 (found: {version or 'none'}). See supabase.com/docs/guides/local-development")
    print("From your project's page on supabase.com:")
    ref = ask("Project ID (Settings > General)", r"[a-z]{20}")
    key = ask("Publishable key (Settings > API Keys)", r"sb_publishable_[\w-]+")
    secret_key = ask("Secret key, same page (not shown while you type)", r"sb_secret_[\w-]+", hidden=True)
    email = ask("E-mail of the user you added", r"[^@\s]+@[^@\s]+\.[^@\s]+")
    p8 = ask("Apple push key, path of the .p8 file (Enter = no push for now)", r".+\.p8", optional=True)
    apns = {}
    if p8:
        pem = Path(p8).expanduser().read_text()
        apns = {"APNS_PRIVATE_KEY": re.sub(r"-----[A-Z ]+-----|\s", "", pem), "APNS_KEY_ID": ask("Its key ID", r"[0-9A-Z]{10}"),
                "APNS_TEAM_ID": ask("Your Apple team ID", r"[0-9A-Z]{10}"),
                "APNS_BUNDLE_ID": ask("The app's bundle ID", r"[\w.-]+")}

    url = f"https://{ref}.supabase.co"
    old = json.loads(remote_file.read_text()) if remote_file.exists() else {}
    if old and old["supabase_url"] != url:
        raise SystemExit(f"{remote_file} belongs to another project. Move it away first if you want to change projects.")
    remote = dict(supabase_url=url, publishable_key=key, bridge_secret=old.get("bridge_secret") or secrets.token_urlsafe(48))

    supabase("db", "push", ref=ref)
    save_private(remote_file, remote)            # before the database knows the secret, so a stop in between loses nothing
    with tempfile.TemporaryDirectory() as d:     # secrets go through a file: a command line is visible to other programs
        sql = f"select private.set_bridge_secret({literal(email)}, {literal(remote['bridge_secret'])}), " \
              f"private.set_push({literal(url)}, {literal(secret_key)});"
        supabase("db", "query", "--file", private_file(d, "setup.sql", sql), ref=ref)
        if apns:
            supabase("secrets", "set", "--env-file", private_file(d, "apns.env", "".join(f"{k}={v}\n" for k, v in apns.items())), ref=ref)
    supabase("functions", "deploy", "--use-api", ref=ref)
    print(f"\nSaved the server's connection in {remote_file} (only you can read it).\n"
          f"For the app, put these in both VantageShared.swift files:\n  vantageSupabaseURL = \"{url}\"\n  vantageSupabaseKey = \"{key}\"\n")
    return remote


def main(argv: list[str]) -> int:
    remote_file = home() / "remote.json"
    if argv[:1] == ["check"]:
        if not remote_file.exists():
            raise SystemExit("No project is set up yet. Run this without `check`.")
        remote = json.loads(remote_file.read_text())
    else:
        remote = setup(remote_file)
    print("Trying the access rules:")
    if not check(remote):
        print("\nFix what failed, then: python3 tools/setup_database.py check")
        return 1
    print("\nThe database is ready. Next, the server: deploy/setup.sh <address>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

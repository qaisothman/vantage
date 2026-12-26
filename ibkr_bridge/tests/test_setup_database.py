"""tools/setup_database.py: what it asks the Supabase CLI to do, and the access rules it tries. With tools/db_test.sh the
rules are tried through Supabase's own API server (PostgREST) on the database the migrations build."""
import importlib.util
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "setup_database.py"
pytestmark = pytest.mark.skipif(not TOOL.exists(), reason="needs the repo")
REF, SECRET, API = "a" * 20, "s" * 40, os.environ.get("VANTAGE_TEST_API")


@pytest.fixture
def tool():
    spec = importlib.util.spec_from_file_location("setup_database", TOOL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def cli(tmp_path, monkeypatch, tool):
    """A stand-in for the Supabase CLI: writes down each command and the file it was given."""
    (tmp_path / "bin").mkdir()
    p = tmp_path / "bin" / "supabase"
    p.write_text(f"""#!/bin/bash
[ "$1" = --version ] && {{ cat {tmp_path}/version; exit; }}
echo "$*" >> {tmp_path}/asked
while [ $# -gt 0 ]; do case "$1" in --file|--env-file) cat "$2" >> {tmp_path}/files; \
  ls -ld "$(dirname "$2")" >> {tmp_path}/modes ;; esac; shift; done
[ ! -f {tmp_path}/fail ]
""")
    p.chmod(0o755)
    (tmp_path / "version").write_text("3.8.0\n")
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    typed = [REF, "sb_publishable_test", "owner@example.com", ""]
    monkeypatch.setattr("builtins.input", lambda q: typed.pop(0))
    monkeypatch.setattr(tool.getpass, "getpass", lambda q: "sb_secret_" + "it's")
    monkeypatch.setattr(tool, "ask", lambda q, pattern, hidden=False, optional=False:
                        (tool.getpass.getpass if hidden else input)(q))
    return typed


def test_setup_sends_no_secret_on_a_command_line_and_keeps_the_servers_secret(tool, cli, tmp_path):
    f = tmp_path / "state" / "remote.json"
    remote = tool.setup(f)
    asked = (tmp_path / "asked").read_text()
    assert [x.split(" --")[0] for x in asked.splitlines()] == ["db push", "db query", "functions deploy"]
    assert all(x.endswith(f"--yes --remote={REF}") for x in asked.splitlines())
    assert "sb_secret" not in asked and remote["bridge_secret"] not in asked
    sql = (tmp_path / "files").read_text()
    assert "set_bridge_secret('owner@example.com', '" + remote["bridge_secret"] in sql and "'sb_secret_it''s'" in sql
    assert (tmp_path / "modes").read_text().startswith("drwx------")
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and json.loads(f.read_text()) == remote
    assert len(remote["bridge_secret"]) >= 32
    cli[:] = [REF, "sb_publishable_test", "owner@example.com", ""]
    assert tool.setup(f)["bridge_secret"] == remote["bridge_secret"]
    cli[:] = ["b" * 20, "sb_publishable_test", "owner@example.com", ""]
    with pytest.raises(SystemExit, match="another project"):
        tool.setup(f)


def test_setup_stops_at_the_first_step_that_fails_and_wants_version_3(tool, cli, tmp_path):
    (tmp_path / "fail").touch()
    with pytest.raises(SystemExit, match="db push"):
        tool.setup(tmp_path / "remote.json")
    assert len((tmp_path / "asked").read_text().splitlines()) == 1 and not (tmp_path / "remote.json").exists()
    (tmp_path / "version").write_text("2.75.0\n")
    with pytest.raises(SystemExit, match="CLI 3"):
        tool.setup(tmp_path / "remote.json")


def test_an_open_door_is_reported(tool):
    """Everything answers 200: each rule must fail, except that the server's own secret works."""
    opened = lambda method, url, key, body=None: (200, '{"disable_signup": false}')
    rows = tool.check_data("x", "k", SECRET, opened) + tool.check_services("x", "k", SECRET, opened)
    assert [name for name, ok, _ in rows if ok] == ["The server's own secret works"]
    down = lambda method, url, key, body=None: (0, "no network")
    assert not any(ok for _, ok, _ in tool.check_data("x", "k", SECRET, down) + tool.check_services("x", "k", SECRET, down))


@pytest.mark.skipif(not API, reason="run by tools/db_test.sh")
def test_the_rules_hold_on_the_real_database(tool):
    def http(method, url, key, body=None):
        cmd = ["docker", "exec", "-i", API, "curl", "-s", "-w", "\n%{http_code}", "-X", method, "-H",
               "Content-Type: application/json", url]
        r = subprocess.run(cmd + (["-d", "@-"] if body is not None else []), input=json.dumps(body), capture_output=True,
                           text=True, timeout=30)
        text, _, code = r.stdout.rpartition("\n")
        return int(code or 0), text
    rows = tool.check_data("http://127.0.0.1:3000", "k", SECRET, http)
    assert [(n, why) for n, ok, why in rows if not ok] == [] and len(tool.tables()) > 10

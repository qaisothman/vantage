"""The files that run on the server: the Docker setup and the scripts."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
pytestmark = pytest.mark.skipif(not (DEPLOY / "docker-compose.yml").exists(), reason="needs the repo")


# ---------------------------------------------------------------- the Docker setup
@pytest.fixture(scope="module")
def services(tmp_path_factory):
    """docker-compose.yml as Docker reads it. Nothing is started."""
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("needs Docker")
    d = tmp_path_factory.mktemp("server")
    shutil.copy(DEPLOY / "docker-compose.yml", d)
    (d / "secrets").mkdir()
    for f in ("gateway.env", "ibkr.json", "secrets/ibkr_password", "secrets/ibkr_password_paper"):
        (d / f).touch()
    r = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["services"]


def test_the_gateway_is_one_exact_image_and_has_no_password_in_its_settings(services):
    g = services["ib-gateway"]
    assert re.search(r"@sha256:[0-9a-f]{64}$", g["image"])
    assert not {"TWS_PASSWORD", "TWS_PASSWORD_PAPER", "VNC_SERVER_PASSWORD"} & set(g["environment"])
    assert g["environment"]["TWS_PASSWORD_FILE"] == "/run/secrets/ibkr_password" and len(g["secrets"]) == 2


def test_nothing_is_open_to_the_outside(services):
    assert [n for n, s in services.items() if s.get("ports")] == []


def test_every_part_runs_restarts_and_has_limits(services):
    assert set(services) == {"ib-gateway", "watch", "protect", "stream", "daily"}
    for name, s in services.items():
        assert s["restart"] == "always" and int(s["mem_limit"]) > 0 and s["logging"]["options"]["max-size"], name
        if name != "ib-gateway":
            assert s["user"] == "1000:1000" and s["environment"]["VANTAGE_STATE"] == "/app/.state", name
    commands = {n: " ".join(s.get("command") or []) for n, s in services.items()}
    assert services["daily"]["environment"]["VANTAGE_GATEWAY"] == services["ib-gateway"]["image"]
    assert "protectd" in commands["protect"] and "remote watch" in commands["watch"]


def test_only_exact_versions_are_installed():
    lines = [x.split("#")[0].strip() for x in (DEPLOY.parent / "ibkr_bridge" / "requirements.txt").read_text().splitlines()]
    assert all("==" in x for x in lines if x) and any(x.startswith("ib_async==") for x in lines)


# ---------------------------------------------------------------- the scripts, on a stand-in server
class Server:
    """A folder that looks like the server's home. `docker` only writes down its orders, and says what the test wants."""

    def __init__(self, home: Path):
        self.home, self.dir, self.asked = home, home / "vantage", home / "docker.log"
        self.dir.mkdir()
        (home / "bin").mkdir()
        for f in [*DEPLOY.glob("*.sh"), DEPLOY / "ibkr.cloud.json", DEPLOY / "vantage.cron"]:
            shutil.copy(f, self.dir)
        self.program("docker", f'''echo "$*" >> {self.asked}; case "$*" in *" logs "*) cat {home}/gateway.log ;; esac''')
        self.gateway_says("")

    def program(self, name: str, body: str) -> None:
        p = self.home / "bin" / name
        p.write_text(f"#!/bin/bash\n{body}\n")
        p.chmod(0o755)

    def gateway_says(self, text: str) -> None:
        (self.home / "gateway.log").write_text(text)

    def run(self, script: str, *args: str, typed: str = "", **env) -> subprocess.CompletedProcess:
        self.asked.write_text("")
        return subprocess.run(["bash", str(self.dir / script), *args], input=typed, capture_output=True, text=True,
                              timeout=30,
                              env={"HOME": str(self.home), "PATH": f"{self.home}/bin:/usr/bin:/bin:/usr/sbin:/sbin", **env})

    def docker(self) -> list[str]:
        return self.asked.read_text().splitlines()


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def mode(p: Path) -> str:
    return oct(p.stat().st_mode & 0o777)


def test_the_paper_login_goes_into_files_only_the_server_user_can_read(server):
    server.gateway_says("IBC: Login has completed")
    password = r"a b$c'd\\e\"f"
    r = server.run("login.sh", typed=f"paperuser\n{password}\n")
    assert r.returncode == 0, r.stdout + r.stderr
    d = server.dir
    assert (d / "secrets/ibkr_password").read_text() == (d / "secrets/ibkr_password_paper").read_text() == password
    assert (d / "gateway.env").read_text() == "TRADING_MODE=paper\nTWS_USERID=paperuser\nTWS_USERID_PAPER=paperuser\n"
    assert [mode(d / f) for f in ("secrets", "secrets/ibkr_password", "gateway.env", "gateway")] == ["0o700", "0o600",
                                                                                                     "0o600", "0o700"]
    assert password not in r.stdout + r.stderr + server.asked.read_text()
    asked = server.docker()
    assert asked[0] == "compose up -d --force-recreate ib-gateway" and asked[-2] == "compose up -d"
    assert asked[-1] == "compose exec -T daily python -m ibkr_bridge papercheck"


def test_the_real_login_comes_after_the_paper_one_and_keeps_it(server):
    assert server.run("login.sh", "--real", typed="realuser\npw\n").returncode == 1 and not server.docker()
    server.gateway_says("Login has completed\nLogin has completed")
    server.run("login.sh", typed="paperuser\npaper-pw\n")
    r = server.run("login.sh", "--real", typed="realuser\nreal-pw\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "TRADING_MODE=both\nTWS_USERID=realuser\nTWS_USERID_PAPER=paperuser" in (server.dir / "gateway.env").read_text()
    assert [(server.dir / "secrets" / f).read_text() for f in ("ibkr_password", "ibkr_password_paper")] == ["real-pw",
                                                                                                            "paper-pw"]


def test_a_new_paper_password_keeps_the_real_login(server):
    server.gateway_says("Login has completed\nLogin has completed")
    server.run("login.sh", typed="paperuser\npaper-pw\n")
    server.run("login.sh", "--real", typed="realuser\nreal-pw\n")
    r = server.run("login.sh", typed="paperuser\nnew-pw\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (server.dir / "gateway.env").read_text() == "TRADING_MODE=both\nTWS_USERID=realuser\nTWS_USERID_PAPER=paperuser\n"
    assert [(server.dir / "secrets" / f).read_text() for f in ("ibkr_password", "ibkr_password_paper")] == ["real-pw",
                                                                                                            "new-pw"]
    assert (server.dir / ".env").read_text() == "GATEWAY_MEMORY=2200m\n"


def test_a_login_that_fails_says_so_and_starts_nothing_else(server):
    server.program("sleep", "exit 0")
    server.gateway_says("IBC: Login failed: invalid username or password")
    r = server.run("login.sh", typed="paperuser\npw\n", LOGIN_TRIES="2")
    assert r.returncode == 1 and "invalid username or password" in r.stdout
    assert "compose up -d" not in server.docker()
    assert server.docker()[-1] == "compose stop ib-gateway"      # no more tries by itself
    assert (server.dir / "gateway.env").read_text() == ""
    assert server.run("login.sh", typed="bad name\npw\n").returncode == 1 and not server.docker()


def test_a_real_account_needs_its_login_the_paper_check_and_yes(server):
    d = server.dir
    shutil.copy(DEPLOY / "ibkr.cloud.json", d / "ibkr.json")
    live = lambda: json.loads((d / "ibkr.json").read_text()).get("live")
    typed = "shield\nU1234567\nYES\n"
    (d / "gateway.env").write_text("TRADING_MODE=paper\n")
    r = server.run("enable-live.sh", typed=typed)
    assert r.returncode == 1 and "login.sh --real" in r.stdout and live() is None
    (d / "gateway.env").write_text("TRADING_MODE=both\n")
    server.program("docker", f'echo "$*" >> {server.asked}; [[ "$*" != *papercheck* ]]')
    r = server.run("enable-live.sh", typed=typed)
    assert r.returncode == 1 and "paper check has to pass" in r.stdout and live() is None
    server.program("docker", f'echo "$*" >> {server.asked}')
    assert server.run("enable-live.sh", typed="shield\nU1234567\nyes\n").returncode == 1 and live() is None
    r = server.run("enable-live.sh", typed=typed)
    assert "without your tap (standing.sh): none" in r.stdout
    assert r.returncode == 0
    assert live() == dict(enabled=True, account="U1234567", host="ib-gateway", port=4003, client_id=27, sleeve_enabled=False)
    server.program("docker", "exit 1")                          # turning it off asks for nothing
    server.run("enable-live.sh", typed="off\n")
    assert live() is None


def test_the_key_is_saved_privately_and_the_cases_run_only_after_yes(server):
    d, key = server.dir, "sk-ant-" + "x" * 9
    assert server.run("set-ai-key.sh", typed="hello\n").returncode == 1 and not (d / "ai.env").exists()
    (d / "ai.env").write_text("AWS_REGION=us-east-1\nANTHROPIC_API_KEY=old\n")
    r = server.run("set-ai-key.sh", typed=f"{key}\nno\n")
    assert r.returncode == 1 and "Claude stays off" in r.stdout and key not in r.stdout + r.stderr
    assert (d / "ai.env").read_text() == f"AWS_REGION=us-east-1\nANTHROPIC_API_KEY={key}\n" and mode(d / "ai.env") == "0o600"
    assert not [x for x in server.docker() if "replay" in x]
    r = server.run("test-claude.sh", typed="YES\n")
    assert r.returncode == 0 and "Claude is on." in r.stdout
    assert server.docker()[0] == "compose exec -T daily python -m ibkr_bridge replay gate"
    assert "why_off" in server.docker()[1]
    server.program("docker", '[[ "$*" != *why_off* ]] || echo "it is switched off in the app"')
    r = server.run("test-claude.sh", typed="YES\n")
    assert r.returncode == 1 and "switched off" in r.stdout and "is on" not in r.stdout
    from ibkr_bridge.trial_gate import MAX_USD
    assert f"${MAX_USD['release']:.0f}" in r.stdout


def test_the_tests_of_an_update_run_on_the_server_too(tmp_path):
    """The server tests an update with only this in its folder. A test that needs the repository must say so itself."""
    shutil.copytree(DEPLOY.parent / "ibkr_bridge", tmp_path / "ibkr_bridge", ignore=shutil.ignore_patterns("__pycache__"))
    r = subprocess.run([sys.executable, "-m", "pytest", "ibkr_bridge/tests", "-q", "-p", "no:cacheprovider", "-k",
                        "own_folder or same_address or deploy"],
                       cwd=tmp_path, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(tmp_path)})
    assert r.returncode == 0, r.stdout[-2000:]


def test_no_timed_job_does_anything_before_the_first_login(server):
    (server.dir / "gateway.env").touch()                       # as install.sh leaves it
    for job in ("sentinel.sh", "watchdog.sh", "backup.sh"):
        assert server.run(job).returncode == 0 and server.docker() == [], job
    assert not (server.dir / "backups").exists() and not (server.dir / "watchdog.log").exists()
    r = server.run("status.sh")
    assert r.returncode == 1 and "login.sh" in r.stdout


def test_every_script_the_timed_jobs_name_is_sent_to_the_server():
    named = set(re.findall(r"~/vantage/([\w-]+)\.sh", "".join(p.read_text() for p in [*DEPLOY.glob("*.sh"),
                                                                                      DEPLOY / "vantage.cron"])))
    for f in ("setup.sh", "ship.sh"):
        sent = {x for g in re.findall(r"deploy/\{([\w,-]+)\}\.sh", (DEPLOY / f).read_text()) for x in g.split(",")}
        assert named <= sent and all((DEPLOY / f"{x}.sh").exists() for x in sent), f


# ---------------------------------------------------------------- setup.sh, from a clean folder to an installed server
@pytest.fixture
def machine(tmp_path, monkeypatch):
    """Your machine and an empty server, both folders here. `ssh` runs the command in the server's folder, so the real rsync
    copies the real files; the programs that would change a server write down what they were asked."""
    home, srv, state = tmp_path / "me", tmp_path / "server", tmp_path / "me" / "my state"
    for d in (home / "bin", srv / "bin", state):
        d.mkdir(parents=True)
    log = tmp_path / "asked"

    def program(folder, name, body):
        (folder / name).write_text(f"#!/bin/bash\n{body}\n")
        (folder / name).chmod(0o755)
    program(home / "bin", "ssh", f'''[ "$1" = -F ] && shift 2
[ "$1" = vantage ] || exit 9
shift; cd {srv} && HOME={srv} PATH={srv}/bin:/usr/bin:/bin:/usr/sbin:/sbin exec bash -c "$*"''')
    for name in ("apt-get", "usermod", "fallocate", "mkswap", "swapon", "install", "docker", "tee"):
        program(srv / "bin", name, f'echo "{name} $*" >> {log}; '
                f'[ "{name} $1 $2" != "docker compose version" ] || [ -f {srv}/has-docker ]')
    program(srv / "bin", "sudo", '[ "$1" = chmod ] || exec "$@"')
    program(srv / "bin", "id", '[ "$1" = -un ] && echo ubuntu || echo 1000')
    program(srv / "bin", "sha256sum", f"cat >> {log}; [ ! -f {srv}/bad-checksum ]")
    program(srv / "bin", "curl", f'echo "curl $*" >> {log}; mkdir -p {srv}/t && '
            f'printf "#!/bin/bash\\necho 3.8.0\\n" > {srv}/t/supabase; '
            f'chmod +x {srv}/t/supabase; tar -czf "$3" -C {srv}/t supabase')
    (state / "remote.json").write_text('{"supabase_url": "https://x", "publishable_key": "k", "bridge_secret": "s"}')
    (home / "key.pem").write_text("key")

    def run(*args):
        log.write_text("")
        r = subprocess.run(["bash", str(DEPLOY / "setup.sh"), *(args or ("192.0.2.1", str(home / "key.pem")))],
                           capture_output=True, text=True,
                           env={"HOME": str(home), "VANTAGE_STATE": str(state),
                                "PATH": f"{home}/bin:/usr/bin:/bin:/usr/sbin:/sbin"}, timeout=60)
        r.asked = log.read_text()
        return r
    run.server, run.state = srv, state
    return run


def test_setup_installs_an_empty_server(machine):
    r = machine()
    assert r.returncode == 0, r.stdout + r.stderr
    v = machine.server / "vantage"
    for f in ("app/ibkr_bridge/broker.py", "app/.state/remote.json", "image/Dockerfile", "image/requirements.txt",
              "docker-compose.yml", "login.sh", "sentinel.sh", "secrets/ibkr_password", "gateway.env", "bin/supabase"):
        assert (v / f).exists(), f
    assert "live" not in json.loads((v / "ibkr.json").read_text()) and (v / "gateway.env").read_text() == ""
    assert "install -yq docker.io docker-compose-v2 docker-buildx" in r.asked and "/etc/cron.d/vantage" in r.asked
    assert "compose up" not in r.asked and "login.sh" in r.stdout                  # nothing starts before the paper login
    assert mode(v / "secrets") == "0o700" and mode(v / "app/.state/remote.json") == "0o600"
    assert mode(machine.state / "ssh_config") == "0o600" and (machine.state / "RUNS_ON_SERVER").exists()


def test_setup_again_keeps_the_servers_code_settings_and_data(machine):
    assert machine().returncode == 0
    v = machine.server / "vantage"
    for f in ("app/ibkr_bridge/broker.py", "app/.state/remote.json", "ibkr.json", "gateway.env", "secrets/ibkr_password"):
        (v / f).write_text("mine")
    (v / "sentinel.sh").write_text("old")
    (machine.server / "has-docker").touch()
    r = machine()
    assert r.returncode == 0, r.stdout + r.stderr
    assert all((v / f).read_text() == "mine" for f in ("app/ibkr_bridge/broker.py", "app/.state/remote.json", "ibkr.json",
                                                       "gateway.env",
                                                       "secrets/ibkr_password"))
    assert (v / "sentinel.sh").read_text() == (DEPLOY / "sentinel.sh").read_text()
    assert "apt-get" not in r.asked and "curl" not in r.asked


def test_an_interrupted_install_is_completed_by_the_next_one(machine):
    v = machine.server / "vantage"
    (v / "app/ibkr_bridge").mkdir(parents=True)                # the connection broke during the first copy
    r = machine()
    assert r.returncode == 0, r.stdout + r.stderr
    assert (v / "app/ibkr_bridge/broker.py").exists() and (v / "app/.state/remote.json").exists()
    assert (machine.state / "reviews.json").exists()


def test_setup_again_starts_the_parts_with_the_new_setup_but_not_the_gateway(machine):
    machine()
    (machine.server / "vantage/gateway.env").write_text("TRADING_MODE=paper\n")
    r = machine()
    assert r.returncode == 0 and "compose up -d --no-deps watch protect stream daily" in r.asked
    assert "type the IBKR" not in r.stdout


def test_setup_stops_before_the_server_when_something_is_missing(machine):
    assert "No SSH key" in machine("192.0.2.1", "/nowhere").stdout
    assert machine("192.0.2.1; rm x", str(machine.state / "remote.json")).returncode == 1
    (machine.state / "remote.json").unlink()
    assert "setup_database.py" in machine().stdout and not (machine.server / "vantage").exists()


def test_a_wrong_checksum_installs_nothing(machine):
    (machine.server / "bad-checksum").touch()
    r = machine()
    assert r.returncode == 1 and "checksum is wrong" in r.stdout
    assert not (machine.server / "vantage/bin/supabase").exists() and "/etc/cron.d" not in r.asked
    assert not (machine.state / "RUNS_ON_SERVER").exists()


# ---------------------------------------------------------------- serverstatus.py
def test_the_status_names_what_needs_the_owner_and_changes_nothing(tmp_path, monkeypatch, capsys):
    from ibkr_bridge import broker, serverstatus
    from ibkr_bridge.config import Config
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Broker:
        def __init__(self, cfg, readonly=False, live=False):
            assert readonly
            if live:
                raise ConnectionError("refused")
        account_state = close = lambda self: None

    class Remote:
        decisions = lambda self: []
    monkeypatch.setattr(broker, "IBKRBroker", Broker)
    cfg = Config(state_dir=str(tmp_path))
    assert serverstatus.show(cfg, None) == 1
    out = capsys.readouterr().out
    assert "remote.json is missing" in out and "watch has not started" in out and "no key" in out
    for f in ("watch_heartbeat", "protect_heartbeat"):
        (tmp_path / f).touch()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert serverstatus.show(cfg, Remote()) == 0 and "FAIL" not in capsys.readouterr().out
    cfg.live.enabled = cfg.standing.exits = True
    assert "without your tap: exits" in serverstatus.rows(cfg, Remote())[-1][2]
    assert serverstatus.show(cfg, Remote()) == 1 and "login.sh --real" in capsys.readouterr().out
    os.utime(tmp_path / "protect_heartbeat", (1, 1))
    assert "protect stopped" in serverstatus.heartbeats(tmp_path, serverstatus.now_utc())[1]
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.skipif(not (DEPLOY.parent / "supabase").exists(), reason="the server has no migrations")
def test_the_database_copy_counts_tables_that_exist():
    """A table that isn't there is skipped without a word, so a wrong name would never be noticed."""
    named = re.search(r'^TABLES="(.+)"', (DEPLOY / "dbcopy.sh").read_text(), re.M)[1].split()
    sql = "\n".join(p.read_text() for p in (DEPLOY.parent / "supabase").rglob("*.sql"))
    made = set(re.findall(r"create table (?:if not exists )?(?:public\.)?(\w+)", sql, re.I))
    assert named and set(named) <= made, set(named) - made

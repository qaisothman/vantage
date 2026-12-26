"""This copy reads and writes only its own folder: never another installation's settings, keys or orders."""
import json
from pathlib import Path

import pytest

from ibkr_bridge import config, protect, stream
from ibkr_bridge.config import Config, load_config
from ibkr_bridge.remote import load_remote

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def other(tmp_path, monkeypatch):
    """A home folder that holds another installation, with files that fail as soon as they are read."""
    d = tmp_path / "home" / ".vantage"
    d.mkdir(parents=True)
    for name in ("ibkr.json", "remote.json", "overrides.json", "ibkr_snapshot.json"):
        (d / name).write_text("not JSON")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for k in ("VANTAGE_IBKR_CONFIG", "VANTAGE_REMOTE", "VANTAGE_STATE"):
        monkeypatch.delenv(k, raising=False)
    return d


def test_the_default_folder_is_inside_the_project_and_git_ignores_it(other):
    assert config.home() == ROOT / ".state" == Path(Config().state_dir) == stream.default_state()
    assert config.settings_file() == ROOT / ".state" / "ibkr.json"
    if (ROOT / "deploy").exists():                      # the server has only the code
        assert ".state/" in (ROOT / ".gitignore").read_text().split()


def test_another_installation_is_never_read(other, tmp_path, monkeypatch):
    monkeypatch.setenv("VANTAGE_STATE", str(tmp_path / "mine"))
    cfg = load_config()
    assert cfg.state_path == tmp_path / "mine" and load_remote(cfg) is None and not cfg.live.enabled
    assert not [f for f, _ in protect._fingerprint() if str(other) in f]


def test_settings_and_phone_link_come_from_the_own_folder(other, tmp_path, monkeypatch):
    mine = tmp_path / "mine"
    mine.mkdir()
    monkeypatch.setenv("VANTAGE_STATE", str(mine))
    (mine / "ibkr.json").write_text(json.dumps({"port": 7497}))
    (mine / "remote.json").write_text(json.dumps(
        {"supabase_url": "https://example.supabase.co", "publishable_key": "k", "bridge_secret": "s"}))
    cfg = load_config()
    assert cfg.port == 7497 and cfg.state_path == mine and load_remote(cfg).secret == "s"
    assert (str(mine / "ibkr.json"), (mine / "ibkr.json").stat().st_mtime) in protect._fingerprint()


def test_the_example_settings_keep_the_own_folder(other):
    assert load_config(str(ROOT / "ibkr_bridge" / "ibkr.example.json")).state_dir == str(ROOT / ".state")


def test_no_code_or_guide_names_the_shared_home_folder():
    files = [ROOT / "README.md", *(ROOT / "ibkr_bridge").glob("*"), *(ROOT / "deploy").glob("*")]
    named = [f.name for f in files if f.is_file() and ("~/.vantage" in f.read_text() or '".vantage"' in f.read_text())]
    assert named == []

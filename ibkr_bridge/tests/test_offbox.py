"""Off-box backup (offbox.py): memory in, secrets and caches out, parts round-trip with a checksum."""
import json
import sqlite3
import tarfile
import io

from ibkr_bridge import offbox


class FakeRemote:
    secret = "s"

    def __init__(self):
        self.parts = {}
        self.meta = {}

    def _rpc(self, fn, body):
        if fn == "bridge_backup_put":
            if body["p_part"] == 0:
                self.parts = {k: v for k, v in self.parts.items() if k[0] != body["p_day"]}
            self.parts[(body["p_day"], body["p_part"])] = body["p_data"]
            self.meta[body["p_day"]] = (body["p_parts"], body["p_sha"])
            return body["p_part"]
        if fn == "bridge_backup_list":
            return [dict(day=d, parts=n, stored=sum(1 for k in self.parts if k[0] == d), sha256=sha)
                    for d, (n, sha) in self.meta.items()]
        if fn == "bridge_backup_get":
            return self.parts.get((body["p_day"], body["p_part"]))
        raise AssertionError(fn)


def make_state(tmp_path):
    db = sqlite3.connect(tmp_path / "ibkr.db")
    db.execute("create table proposals (id text)")
    db.execute("insert into proposals values ('p1')")
    db.commit()
    db.close()
    (tmp_path / "alerts.json").write_text(json.dumps([{"id": "a"}]))
    (tmp_path / "remote.json").write_text(json.dumps({"bridge_secret": "TOP"}))
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "rules.json").write_text("[]")
    (tmp_path / "ai" / "last-review.txt").write_text("raw answer")
    (tmp_path / "analysis").mkdir()
    (tmp_path / "analysis" / "daily.json").write_text("{}")
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "cut.json").write_text("{}")
    (tmp_path / "evidence" / "closes-2026-11-05.json").write_text("{}")


def test_memory_in_secrets_and_caches_out(tmp_path):
    make_state(tmp_path)
    data, man = offbox.build(tmp_path)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        names = set(t.getnames())
        db = t.extractfile("ibkr.db").read()
    assert {"ibkr.db", "alerts.json", "ai/rules.json", "evidence/cut.json", "MANIFEST.json"} <= names
    assert "remote.json" not in names and "ai/last-review.txt" not in names
    assert "analysis/daily.json" not in names and "evidence/closes-2026-11-05.json" not in names
    assert db[:15] == b"SQLite format 3"


def test_upload_and_restore_round_trip(tmp_path, monkeypatch):
    make_state(tmp_path)
    monkeypatch.setattr(offbox, "CHUNK", 200)                    # many parts
    r = FakeRemote()
    out = offbox.run(tmp_path, r)
    assert out["ok"] and out["parts"] > 1
    got = offbox.restore(r, out["day"], tmp_path / "back.tar.gz")
    assert got["sha256"] == out["sha256"] and got["files"] >= 5
    assert offbox.age_hours(tmp_path) < 1

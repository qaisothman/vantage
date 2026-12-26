"""Off-box backup: a copy of the server's state kept outside the server it protects.

Once a day (deploy/backup.sh, 04:30 server time) the system's MEMORY (what can't be rebuilt from IBKR, Yahoo or
a re-run) is packed, compressed and stored in Supabase (`bridge_backups`, 7 days kept, secret-gated RPCs):
  - the order store ibkr.db (+ bridge.db), copied with SQLite's backup API (a raw copy of a live db can be
    torn)
  - every top-level state file (alerts, tripwires, the loss brake, the standing ledger ...)
  - memory folders: Claude's rules / settings / switches / reviews / waits, the theses, the swing desk's plans,
    the journal's fills, decisions, evidence, audit cursor, desk, corporate actions
Left out on purpose: caches that rebuild themselves (analysis, option chains, price history, news, macro), Claude's raw
answers and images, logs, and remote.json (the bridge secret never leaves the server).

restore(day, dest) rebuilds the tar.gz from the parts and checks its SHA-256. CLI: `offbox [--dry]`,
`offbox list`, `offbox restore YYYY-MM-DD /path/out.tar.gz`.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

CHUNK = 900_000                     # base64 chars per RPC call (~0.9 MB request)
MAX_TOP_FILE = 3_000_000            # bytes — a top-level state file larger than this is a cache
MAX_DIR_FILE = 2_000_000
DBS = ("ibkr.db", "bridge.db")
NEVER = {"remote.json", "remote.json.bak", "ibkr.json"}
TOP_EXT = (".json", ".jsonl")
MEMORY_DIRS = {
    "ai": ("rules.json", "settings.json", "sysctl.json", "reviews.json", "waits.json", "usage.json", "alerts.json",
           "answers.json"),
    "journal": None, "decisions": None, "evidence": None, "audit": None, "desk": None, "swingdesk": None,
    "agentic": ("queue.json", "log.json"), "stopaudit": ("last.json",),
    "news": ("material.json",), "mind": ("theses.json", "history.jsonl"), "assign": None, "weekscore": None,
    "learned": ("cases.json", "trust.json"),
}
STATUS = "offbox/last.json"


def _db_copy(src: Path) -> bytes | None:
    if not src.exists():
        return None
    with tempfile.TemporaryDirectory() as td:
        dst = Path(td) / src.name
        s = sqlite3.connect(str(src), timeout=30)
        d = sqlite3.connect(str(dst))
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
        return dst.read_bytes()


def files(state) -> list[tuple[str, Path]]:
    """(name in the archive, path) of every memory file. (pure over the folder)"""
    state = Path(state)
    out = []
    for p in sorted(state.iterdir()) if state.exists() else []:
        if p.is_file() and p.suffix in TOP_EXT and p.name not in NEVER and p.stat().st_size <= MAX_TOP_FILE:
            out.append((p.name, p))
    for d, names in MEMORY_DIRS.items():
        base = state / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.suffix not in TOP_EXT or p.stat().st_size > MAX_DIR_FILE:
                continue
            if names is not None and p.name not in names:
                continue
            if p.name.startswith("closes-"):            # price caches rebuild themselves
                continue
            out.append((str(p.relative_to(state)), p))
    return out


def build(state) -> tuple[bytes, dict]:
    """-> (tar.gz bytes, manifest)."""
    state = Path(state)
    buf = io.BytesIO()
    man = dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"), files=0, raw=0, dbs=[])
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=9) as tar:
        def add(name, data: bytes):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = int(datetime.now(timezone.utc).timestamp())
            tar.addfile(ti, io.BytesIO(data))
            man["files"] += 1
            man["raw"] += len(data)
        for n in DBS:
            try:
                b = _db_copy(state / n)
            except sqlite3.Error as e:
                man.setdefault("errors", []).append(f"{n}: {e}")
                b = None
            if b:
                add(n, b)
                man["dbs"].append(n)
        for name, p in files(state):
            try:
                add(name, p.read_bytes())
            except OSError as e:
                man.setdefault("errors", []).append(f"{name}: {e}")
        add("MANIFEST.json", json.dumps(man).encode())
    return buf.getvalue(), man


def upload(remote, data: bytes, day: date | None = None) -> dict:
    day = day or datetime.now(timezone.utc).date()
    sha = hashlib.sha256(data).hexdigest()
    b64 = base64.b64encode(data).decode()
    parts = [b64[i:i + CHUNK] for i in range(0, len(b64), CHUNK)] or [""]
    if len(parts) > 64:
        raise ValueError(f"backup too big for the off-box store ({len(data) / 1e6:.1f} MB)")
    for i, chunk in enumerate(parts):
        remote._rpc("bridge_backup_put", {"p_secret": remote.secret, "p_day": day.isoformat(), "p_part": i,
                                          "p_parts": len(parts), "p_data": chunk, "p_sha": sha})
    return dict(day=day.isoformat(), parts=len(parts), bytes=len(data), sha256=sha)


def listing(remote) -> list[dict]:
    return remote._rpc("bridge_backup_list", {"p_secret": remote.secret}) or []


def restore(remote, day: str, dest) -> dict:
    rows = [r for r in listing(remote) if str(r.get("day")) == str(day)]
    if not rows:
        raise ValueError(f"no off-box backup for {day}")
    r = rows[0]
    if int(r["stored"]) != int(r["parts"]):
        raise ValueError(f"backup {day} is incomplete ({r['stored']} of {r['parts']} parts)")
    b64 = "".join(remote._rpc("bridge_backup_get", {"p_secret": remote.secret, "p_day": day, "p_part": i}) or ""
                  for i in range(int(r["parts"])))
    data = base64.b64decode(b64)
    sha = hashlib.sha256(data).hexdigest()
    if r.get("sha256") and sha != r["sha256"]:
        raise ValueError(f"backup {day} failed its checksum")
    Path(dest).write_bytes(data)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = tar.getnames()
    return dict(day=day, bytes=len(data), files=len(names), sha256=sha, dest=str(dest))


def run(state, remote, dry: bool = False) -> dict:
    data, man = build(state)
    out = dict(man, compressed=len(data))
    if not dry:
        out.update(upload(remote, data))
        out["ok"] = True
        p = Path(state) / STATUS
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        os.replace(tmp, p)
    return out


def age_hours(state) -> float | None:
    try:
        d = json.loads((Path(state) / STATUS).read_text())
        return (datetime.now(timezone.utc) - datetime.fromisoformat(d["at"])).total_seconds() / 3600
    except Exception:  # noqa: BLE001
        return None

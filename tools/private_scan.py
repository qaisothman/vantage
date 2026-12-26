"""Finds private data before a commit: keys, account numbers, addresses, e-mails, home paths.

    python tools/private_scan.py            scan every file git would commit (or the whole folder without git)
    python tools/private_scan.py --staged   scan only the staged files

Exit code 1 when something is found. The output names the file, the line and the kind of data, never the value.

Words that only you know are private (your name, your company, a real account number) go into `.private-words`,
one per line. Git ignores that file.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".state", ".claude", "xcuserdata", "DerivedData"}
MAX_BYTES = 5_000_000
PICTURES = {".png", ".jpg", ".jpeg", ".heic", ".ico", ".pdf"}

# Account numbers made up for tests and examples. Any other one is treated as real.
EXAMPLE_ACCOUNTS = {"U1234567", "DU1234567", "U7654321", "U1000001", "U2000002", "U3000003", "U6666666",
                    "U9999999"}

RULES: list[tuple[str, re.Pattern]] = [
    ("Anthropic key", re.compile(r"sk-ant-[\w-]{10,}")),
    ("Supabase secret key", re.compile(r"\bsb_secret_[\w-]{10,}")),
    ("Supabase publishable key", re.compile(r"\bsb_publishable_(?!test\b)[\w-]{10,}")),
    ("JSON web token", re.compile(r"\beyJ[\w-]{15,}\.[\w-]{15,}\.")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----\s*[A-Za-z0-9+/]{20}")),
    ("Supabase project address", re.compile(r"\b[a-z]{20}\.supabase\.(?:co|in)\b")),
    ("Supabase project id", re.compile(r"project(?:_ref|_id)?\W{1,4}[a-z]{20}\b")),
    ("home folder path", re.compile(r"/(?:Users|home)/(?!(?:ubuntu|ibgateway)\b)[A-Za-z][\w.-]+")),
    ("e-mail address", re.compile(r"\b[\w.+-]+@(?!example\.)[\w-]+\.(?:com|io|dev|net|org|app|ac|co)\b")),
    ("Apple team", re.compile(r"DEVELOPMENT_TEAM = \"?[0-9A-Z]{10}\b")),
]
ACCOUNT = re.compile(r"\bD?U\d{6,9}\b")
IP = re.compile(r"(?<![\d.])(?<!supabase/postgres:)(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")


def is_public_ip(m: re.Match) -> bool:
    a, b, c, d = (int(x) for x in m.groups())
    if max(a, b, c, d) > 255:
        return False
    local = a in (0, 10, 127) or (a, b) in ((192, 168), (169, 254)) or (a == 172 and 16 <= b <= 31)
    example = (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113)) or (a, b, c, d) == (1, 2, 3, 4)
    return not (local or example)


def private_words(root: Path = ROOT) -> list[re.Pattern]:
    f = root / ".private-words"
    words = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    return [re.compile(re.escape(w.strip()), re.I) for w in words if w.strip() and not w.startswith("#")]


def scan_text(text: str, words: list[re.Pattern] = ()) -> list[tuple[int, str]]:
    """-> [(line number, kind of data)]"""
    found = []
    for kind, rule in RULES:
        found += [(text.count("\n", 0, m.start()) + 1, kind) for m in rule.finditer(text)]
    found += [(text.count("\n", 0, m.start()) + 1, "account number") for m in ACCOUNT.finditer(text)
              if m.group(0) not in EXAMPLE_ACCOUNTS]
    found += [(text.count("\n", 0, m.start()) + 1, "server address") for m in IP.finditer(text) if is_public_ip(m)]
    for w in words:
        found += [(text.count("\n", 0, m.start()) + 1, "private word") for m in w.finditer(text)]
    return sorted(set(found))


def files(root: Path = ROOT, staged: bool = False) -> list[Path]:
    if (root / ".git").exists():
        cmd = ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=d"] if staged else \
              ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout
        return [root / f for f in out.split("\0") if f and (root / f).is_file()]
    return [p for p in root.rglob("*") if p.is_file() and not SKIP_DIRS & set(p.relative_to(root).parts)
            and p.name != ".private-words"]


def main(argv: list[str]) -> int:
    words, bad, n = private_words(), 0, 0
    for p in files(staged="--staged" in argv):
        n += 1
        rel = p.relative_to(ROOT).as_posix()
        hits = [(0, "private word in the file name") for w in words if w.search(rel)]
        if p.stat().st_size > MAX_BYTES:
            hits.append((0, "file too large to scan"))
        else:
            try:
                hits += scan_text(p.read_text(encoding="utf-8"), words)
            except UnicodeDecodeError:
                if p.suffix.lower() not in PICTURES:
                    hits.append((0, "binary file, not scanned"))
        for line, kind in hits:
            bad += 1
            print(f"{rel}:{line}: {kind}")
    print(f"{n} files scanned, {bad} found" if bad else f"{n} files scanned, nothing found")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

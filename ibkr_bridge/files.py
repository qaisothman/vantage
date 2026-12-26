"""The small state files: saved whole (a crash leaves the old file or the new one), and a damaged one is never taken for an
empty one."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class Unreadable(RuntimeError):
    pass


def read(path, default):
    """The JSON in a file. A file that isn't there yet is the default; one that can't be read is an error, so that a check
    doesn't go on as if nothing was set in it."""
    path = Path(path)
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise Unreadable(f"{path.name} can't be read") from e
    if not isinstance(doc, type(default)):
        raise Unreadable(f"{path.name} can't be read")
    return doc


def write(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

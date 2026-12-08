"""Periodic exchange of explicitly shared entries and preparation of human-reviewed merges."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .store import Memory


def exchange(memory: Memory, directory: Path) -> dict[str, Any]:
    if memory.group is None or not memory.user:
        raise ValueError("configure a group memory and member identity before exchanging entries")
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(memory.user.encode()).hexdigest()
    output = directory / f"{name}.jsonl"
    # flock on the shared directory also works for members with different login umasks.
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = [e for e in memory.entries(merged=True)
                   if e.scope == "group" and e.author == memory.user]
        with tempfile.NamedTemporaryFile("w", dir=directory, delete=False,
                                         encoding="utf-8") as stream:
            for e in entries:
                stream.write(json.dumps(e.to_dict(), ensure_ascii=False) + "\n")
        temp = Path(stream.name)
        temp.chmod(directory.stat().st_mode & 0o666)
        os.replace(temp, output)
        received = {p.name: memory.absorb(p, "group") for p in sorted(directory.glob("*.jsonl"))
                    if p != output and p.is_file() and not p.is_symlink()}
    finally:
        os.close(lock)
    return {"published": len(entries), "received": received}

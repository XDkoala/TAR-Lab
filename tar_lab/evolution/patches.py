"""Install the exact platform-source changes reviewed by a human, outside work orders."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tar_lab.core.ledger import Event, Ledger

INSTALL = Path(__file__).resolve().parents[2]
YES = "安装并验证 / Install and verify"
NO = "不安装 / Do not install"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run(args: list[str], cwd: Path, data: bytes | None = None) -> bytes:
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True, timeout=90, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace")[-1500:] or f"{args[0]} failed")
    return result.stdout


def _target(root: Path, name: str) -> Path:
    if not re.fullmatch(r"(?:tar_lab|tests)/(?:[\w]+/)*[\w]+\.py", name, re.ASCII):
        raise ValueError(f"expected a TAR-Lab Python source path: {name}")
    path = root / name
    if path.resolve() != path or (path.exists() and not stat.S_ISREG(path.stat().st_mode)):
        raise ValueError(f"expected a regular file: {name}")
    return path


def _contents(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _hash(path: Path) -> str | None:
    data = _contents(path)
    return None if data is None else digest(data)


def _replace(path: Path, data: bytes | None) -> None:
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o644)
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def prepare(project: Path, relative: str, install: Path | None = None) -> dict[str, Any]:
    """Stage and syntax-check in isolation. Never import unapproved code."""
    install = (install or INSTALL).resolve()
    ws = (project / "workspace").resolve()
    path = (ws / relative).resolve()
    if not relative or Path(relative).is_absolute() or not path.is_relative_to(ws) or not path.is_file():
        raise ValueError("patch must be a workspace-relative file")
    patch = path.read_bytes()
    if re.search(rb"^(old mode |new mode |rename |copy |(?:new file|deleted file) mode (?!100644))",
                 patch, re.MULTILINE):
        raise ValueError("patch must contain regular source edits, without permission changes")
    archive = project / "maintenance" / "blobs"
    files = {}
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        _run(["git", "init", "-q"], stage)
        names = _run(["git", "apply", "--numstat", "-z", "-"], stage, patch)
        for row in names.rstrip(b"\0").split(b"\0"):
            _, _, raw = row.split(b"\t", 2)
            name = raw.decode()
            target = _target(install, name)
            before = _contents(target)
            if before is not None:
                _replace(stage / name, before)
            files[name] = {"before": _hash(stage / name)}
        _run(["git", "apply", "--whitespace=nowarn", "-"], stage, patch)
        for name, hashes in files.items():
            candidate = _target(stage, name)
            after = _contents(candidate)
            if after is not None:
                compile(after, name, "exec")
            hashes["after"] = _hash(candidate)
            before = _contents(_target(install, name))
            if (digest(before) if before is not None else None) != hashes["before"]:
                raise ValueError(f"source changed during review: {name}")
            for blob in (before, after):
                if blob is not None:
                    _replace(archive / digest(blob), blob)
    if not files or any(h["before"] == h["after"] for h in files.values()):
        raise ValueError("expected source changes (mode changes alone are unsupported)")
    _replace(archive / digest(patch), patch)
    return {"sha256": digest(patch), "install": str(install), "path": relative, "files": files}


@contextmanager
def _install_lock(root: Path) -> Iterator[None]:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _blob(project: Path, key: str | None) -> bytes | None:
    if key is None:
        return None
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("invalid patch blob identifier")
    data = (project / "maintenance" / "blobs" / key).read_bytes()
    if digest(data) != key:
        raise ValueError("reviewed source blob has changed")
    return data


def _verify(install: Path, files: Mapping[str, Any]) -> None:
    modules = [n for n, h in files.items() if n.startswith("tar_lab/") and h["after"]]
    script = """import importlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
for name in sys.argv[2:]:
    module = name[:-3].replace('/', '.').removesuffix('.__init__')
    loaded = importlib.import_module(module)
    assert pathlib.Path(loaded.__file__).resolve() == root / name, name
"""
    with tempfile.TemporaryDirectory() as tmp:
        _run([sys.executable, "-I", "-B", "-X", f"pycache_prefix={tmp}", "-c", script,
              str(install), *modules], install)


def apply_approved(ledger: Ledger, qid: str, install: Path | None = None) -> Event:
    """Only an explicit reply to a bound proposal authorizes writes. Replay after a crash."""
    root = (install or INSTALL).resolve()
    project = ledger.path.parent
    with _install_lock(root):
        events = ledger.events()
        proposals = [e for e in events if e.kind in ("user.question", "maintenance.bound")
                     and e.payload.get("qid") == qid and e.payload.get("purpose") == "platform_patch"]
        if len(proposals) != 1:
            raise ValueError("expected one reviewed patch proposal")
        proposal = proposals[0].payload
        receipt = proposal["patch"]
        replies = [e for e in events if e.kind == "user.reply" and e.payload["qid"] == qid]
        if len(replies) != 1 or replies[0].payload.get("auto") is not False or (
                replies[0].payload["answer"] != proposal["approved_answer"]):
            raise ValueError("explicit human installation approval required")
        reply = replies[0]
        if proposals[0].kind == "maintenance.bound":
            questions = [e for e in events if e.kind == "user.question" and e.payload["qid"] == qid]
            if (len(questions) != 1 or questions[0].seq != proposal.get("question_seq")
                    or reply.seq != proposal.get("reply_seq")
                    or not questions[0].seq < reply.seq < proposals[0].seq):
                raise ValueError("binding must identify the original question and human reply")
        elif reply.seq <= proposals[0].seq:
            raise ValueError("approval must follow its proposal")
        if str(root) != receipt["install"]:
            raise ValueError("this approval belongs to another installation")
        for event in events:
            if event.kind == "maintenance.verified" and event.payload["qid"] == qid:
                return event
        _blob(project, receipt["sha256"])
        files = receipt["files"]
        meta = {"qid": qid, "sha256": receipt["sha256"], "reply_seq": replies[0].seq}
        started = any(e.kind == "maintenance.installing" and e.payload == meta for e in events)
        for name, hashes in files.items():
            current = _hash(_target(root, name))
            if current != hashes["before"] and not (started and current == hashes["after"]):
                raise ValueError(f"source differs from reviewed baseline: {name}")
            for key in ("before", "after"):
                _blob(project, hashes[key])
        if not started:
            ledger.append("maintenance.installing", None, meta)
        try:
            for name, hashes in files.items():
                path = _target(root, name)
                if _hash(path) == hashes["before"]:
                    _replace(path, _blob(project, hashes["after"]))
                if _hash(path) != hashes["after"]:
                    raise ValueError(f"installation verification failed: {name}")
            _verify(root, files)
        except (OSError, ValueError, subprocess.SubprocessError):
            for name, hashes in reversed(list(files.items())):
                path = _target(root, name)
                if _hash(path) == hashes["after"]:
                    _replace(path, _blob(project, hashes["before"]))
            ledger.append("maintenance.rolled_back", None, meta)
            raise
        return ledger.append("maintenance.verified", None, {**meta, "files": files})


def handle_replies(ledger: Ledger) -> None:
    events = ledger.events()
    proposals = {e.payload["qid"]: e.payload["approved_answer"] for e in events
                 if e.kind in ("user.question", "maintenance.bound")
                 and e.payload.get("purpose") == "platform_patch"}
    completed = {e.payload["qid"] for e in events
                 if e.kind in ("maintenance.verified", "maintenance.failed")}
    for e in events:
        if (e.kind == "user.reply" and (qid := e.payload["qid"]) in proposals
                and qid not in completed and e.payload.get("auto") is False
                and e.payload["answer"] == proposals[qid]):
            try:
                apply_approved(ledger, e.payload["qid"])
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                ledger.append("maintenance.failed", None, {"qid": e.payload["qid"],
                                                           "error": str(exc)})


def question(project: Path, qid: str, request: Mapping[str, Any]) -> dict[str, Any]:
    patch = prepare(project, request["evidence"].strip())
    detail = json.dumps(list(patch["files"]), ensure_ascii=False)
    return {"qid": qid, "purpose": "platform_patch", "kind": "approval", "point": "none",
            "text": f"{request['text']}\n{patch['path']}\nSHA-256 {patch['sha256']}\n{detail}",
            "options": [NO, YES], "default": NO, "approved_answer": YES, "patch": patch}

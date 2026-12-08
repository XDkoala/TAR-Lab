"""Commands, background jobs, file transfer and hashing on a remote machine over SSH.

Everything goes through one command prefix (``ssh -o BatchMode=yes <alias>``), so tests run
the same code with ``bash -c`` against a local directory. The remote side needs only a POSIX
shell, coreutils and tar. Files travel as tar streams; what comes back is unpacked here
with every member checked (regular files and directories under the asked path only: no
absolute paths, ``..``, links or devices), so a remote machine cannot write outside the
directory it was asked for.

Long commands run as background jobs (``setsid nohup``) under ``.tarlab/jobs/<id>/`` in the
remote work directory (``log``, ``exit``, ``pid``), so a dropped connection or a tool
timeout does not kill a training run.
"""

from __future__ import annotations

import io
import re
import secrets
import shlex
import subprocess
import tarfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .config import Host, RemoteError

JOBS = ".tarlab/jobs"
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30",
               "-o", "ServerAliveCountMax=4")
_JOB_ID = re.compile(r"j[0-9a-f]{8}")


@dataclass(frozen=True)
class Completed:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


@dataclass
class Transport:
    host: Host
    prefix: tuple[str, ...] = ()  # default: ssh with SSH_OPTIONS to host.ssh

    def __post_init__(self) -> None:
        if not self.prefix:
            self.prefix = ("ssh", *SSH_OPTIONS, self.host.ssh)

    @property
    def workdir(self) -> str:
        return self.host.workdir

    def _argv(self, script: str) -> list[str]:
        return [*self.prefix, script]

    def sh(self, script: str, *, timeout: float = 120, stdin: bytes | None = None,
           cwd: bool = True) -> Completed:
        """Run ``script`` remotely (in the work directory unless ``cwd`` is false)."""
        if cwd:
            wd = shlex.quote(self.workdir)
            script = f"mkdir -p {wd} && cd {wd} && {script}"
        try:
            run = subprocess.run(self._argv(script), input=stdin, capture_output=True,
                                 timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RemoteError(f"timed out after {timeout:g} s") from exc
        except OSError as exc:
            raise RemoteError(str(exc)) from exc
        return Completed(run.returncode, run.stdout.decode("utf-8", "replace"),
                         run.stderr.decode("utf-8", "replace"))

    # ---- probing and stopping -------------------------------------------------------

    def probe(self) -> dict[str, str]:
        """Whether the machine answers, and what GPU and disk it has."""
        done = self.sh("nvidia-smi --query-gpu=name,memory.total --format=csv,noheader "
                       "2>/dev/null || echo no-gpu; df -h . | tail -n 1", timeout=60)
        if not done.ok:
            raise RemoteError(f"cannot reach {self.host.ssh}: "
                              f"{(done.stderr or done.stdout).strip()[:500]}")
        lines = done.stdout.strip().splitlines()
        return {"gpu": "; ".join(lines[:-1]) or "unknown", "disk": lines[-1] if lines else ""}

    def shutdown(self) -> Completed:
        return self.sh(self.host.shutdown_command, timeout=60, cwd=False)

    # ---- commands and jobs ----------------------------------------------------------

    def run(self, command: str, timeout: float) -> Completed:
        return self.sh(f"bash -lc {shlex.quote(command)}", timeout=timeout)

    def start_job(self, command: str) -> str:
        job = f"j{secrets.token_hex(4)}"
        d = f"{JOBS}/{job}"
        inner = f"(\n{command}\n)\nprintf '%s' $? > {d}/exit"  # a subshell: `exit` in it
        script = (f"mkdir -p {d} && printf '%s' {shlex.quote(command)} > {d}/command && "
                  f"(setsid nohup bash -lc {shlex.quote(inner)} > {d}/log 2>&1 < /dev/null & "
                  f"echo $! > {d}/pid) && echo started")
        done = self.sh(script, timeout=60)
        if not done.ok or "started" not in done.stdout:
            raise RemoteError(f"could not start the job: {(done.stderr or done.stdout)[:500]}")
        return job

    def job(self, job: str, tail: int = 60) -> dict[str, object]:
        d = self._job_dir(job)
        done = self.sh(f"test -d {d} || {{ echo missing; exit 3; }}; "
                       f"if test -f {d}/exit; then echo \"exit $(cat {d}/exit)\"; "
                       f"elif kill -0 \"$(cat {d}/pid 2>/dev/null)\" 2>/dev/null; then "
                       f"echo running; else echo stopped; fi; tail -n {int(tail)} {d}/log",
                       timeout=60)
        if done.code == 3:
            raise RemoteError(f"no job {job}")
        first, _, log = done.stdout.partition("\n")
        state, _, code = first.partition(" ")
        return {"job": job, "state": "finished" if state == "exit" else state,
                "exit_code": int(code) if code.strip().lstrip("-").isdigit() else None,
                "log_tail": log}

    def kill(self, job: str) -> None:
        d = self._job_dir(job)
        self.sh(f"pid=$(cat {d}/pid 2>/dev/null) && kill -TERM -- -$pid 2>/dev/null; "
                f"kill -TERM $pid 2>/dev/null; true", timeout=60)

    def jobs(self) -> list[str]:
        done = self.sh(f"ls {JOBS} 2>/dev/null || true", timeout=60)
        return [j for j in done.stdout.split() if _JOB_ID.fullmatch(j)]

    def _job_dir(self, job: str) -> str:
        if not _JOB_ID.fullmatch(job):
            raise RemoteError(f"not a job id: {job!r}")
        return f"{JOBS}/{job}"

    # ---- files ----------------------------------------------------------------------

    def push(self, local_root: Path, rels: Sequence[str]) -> int:
        """Copy workspace files (and directories) to the same paths remotely; returns the
        bytes sent."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel in rels:
                tar.add(local_root / rel, arcname=_safe(rel), recursive=True,
                        filter=_no_links)
        data = buf.getvalue()
        done = self.sh("tar -xf - --no-same-owner", stdin=data, timeout=max(120, len(data) / 2e6))
        if not done.ok:
            raise RemoteError(f"push failed: {(done.stderr or done.stdout)[:500]}")
        return len(data)

    def pull(self, rel_dir: str, local_root: Path, exclude: Sequence[str] = ()) -> list[str]:
        """Copy the remote ``rel_dir`` back into ``local_root``, except what is under an
        ``exclude`` path; returns the files written. Only regular files and directories under
        ``rel_dir`` are accepted."""
        rel = _safe(rel_dir)
        done = self._raw(f"test -e {shlex.quote(rel)} && tar -cf - {shlex.quote(rel)}")
        if done.returncode != 0:
            raise RemoteError(f"nothing to pull at {rel} "
                              f"({done.stderr.decode('utf-8', 'replace')[:300].strip()})")
        written = []
        base = PurePosixPath(rel)
        with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as tar:
            for m in tar.getmembers():
                name = PurePosixPath(_safe(m.name))
                if name != base and base not in name.parents:
                    raise RemoteError(f"the remote sent {m.name}, outside {rel}")
                if not (m.isfile() or m.isdir()):
                    raise RemoteError(f"the remote sent a link or device: {m.name}")
            skip = [PurePosixPath(_safe(x)) for x in exclude]
            for m in tar.getmembers():
                name = PurePosixPath(_safe(m.name))
                if any(name == x or x in name.parents for x in skip):
                    continue
                target = local_root / m.name
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                assert src is not None
                target.write_bytes(src.read())
                written.append(m.name)
        return sorted(written)

    def hashes(self, rels: Sequence[str]) -> dict[str, str | None]:
        """SHA-256 of remote files (``None`` when missing)."""
        if not rels:
            return {}
        names = " ".join(shlex.quote(_safe(r)) for r in rels)
        done = self.sh(f"for f in {names}; do if [ -f \"$f\" ]; then sha256sum -- \"$f\"; "
                       f"else printf 'MISSING  %s\\n' \"$f\"; fi; done", timeout=600)
        if not done.ok:
            raise RemoteError(f"hashing failed: {(done.stderr or done.stdout)[:500]}")
        out: dict[str, str | None] = {}
        for line in done.stdout.splitlines():
            digest, _, name = line.partition("  ")
            out[name.lstrip("*")] = None if digest == "MISSING" else digest
        return out

    def _raw(self, script: str) -> subprocess.CompletedProcess[bytes]:
        wd = shlex.quote(self.workdir)
        try:
            return subprocess.run(self._argv(f"cd {wd} && {script}"), capture_output=True,
                                  timeout=1800, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RemoteError(str(exc)) from exc


def _safe(rel: str) -> str:
    """A workspace-relative POSIX path, or RemoteError."""
    p = PurePosixPath(rel.strip())
    if not rel.strip() or p.is_absolute() or ".." in p.parts:
        raise RemoteError(f"not a workspace-relative path: {rel!r}")
    return p.as_posix()


def _no_links(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return info if info.isfile() or info.isdir() else None

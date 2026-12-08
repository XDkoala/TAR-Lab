"""Commands, background jobs, file transfer and hashing on a remote machine over SSH.

Everything goes through one command prefix (``ssh -o BatchMode=yes <alias>``), so tests run
the same code with ``bash -c`` against a local directory. The remote side needs only a POSIX
shell, coreutils and tar. Files travel as tar streams; what comes back is unpacked here
with every member checked (regular files and directories under the asked path only: no
absolute paths, ``..``, links or devices), so a remote machine cannot write outside the
directory it was asked for.

Every command run in the work directory touches ``.tarlab/contact``. A watchdog left on the
machine (``start_watchdog``) reads it: when the platform has been out of touch and no job
has run for the configured time, the machine stops itself, so a platform that died or lost
its network does not leave a billed machine on. It never interrupts a running job.

Long commands run as background jobs (``setsid nohup``, or ``sbatch`` on a Slurm host) under
``.tarlab/jobs/<id>/`` in the remote work directory (``run.sh``, ``log``, ``exit``, ``pid``),
so a dropped connection or a tool timeout does not kill a training run. Exclusive jobs take
a lock on the GPU (``flock``), so a second one waits, queued, until the first ends. Each
job has ``TARLAB_CHECKPOINT_DIR`` (``checkpoints/<id>/``) and ``TARLAB_RESUME`` (0, or how
many times it was resumed): a job the machine's time cap stopped is resumed with the same
command and loads its last checkpoint.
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
CONTACT, WATCHDOG = ".tarlab/contact", ".tarlab/watchdog"
# Runs in the work directory. Quiet time counts from the later of the platform's last contact
# and the last moment a job was running.
_WATCHDOG = f"""\
limit=$1; every=$2; shift 2
touch {WATCHDOG}/active
while sleep "$every"; do
  [ -d {WATCHDOG} ] || exit 0
  for d in {JOBS}/*/; do
    [ -f "$d/exit" ] && continue
    pid=$(cat "$d/pid" 2>/dev/null) || continue
    if kill -0 "$pid" 2>/dev/null; then touch {WATCHDOG}/active; break; fi
  done
  now=$(date +%s)
  a=$(stat -c %Y {CONTACT} 2>/dev/null || echo 0)
  b=$(stat -c %Y {WATCHDOG}/active 2>/dev/null || echo 0)
  last=$(( a > b ? a : b ))
  if [ $(( now - last )) -ge "$limit" ]; then
    echo "$(date -u +%FT%TZ) no contact and no job for $(( now - last )) s: stopping" \
      >> {WATCHDOG}/log
    "$@"
    exit 0
  fi
done
"""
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
            script = (f"mkdir -p {wd}/.tarlab && cd {wd} && touch {CONTACT} && "
                      f"{script}")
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

    def start_watchdog(self, quiet_seconds: float, every_seconds: float = 60) -> None:
        """Leave a watchdog on the machine (replacing an earlier one): it runs the host's
        shutdown command once there has been no contact from the platform and no running
        job for ``quiet_seconds``."""
        w = WATCHDOG
        stop = shlex.quote(self.host.shutdown_command)
        script = (f"mkdir -p {w} && "
                  f"{{ pid=$(cat {w}/pid 2>/dev/null) && kill -TERM -- -$pid 2>/dev/null; "
                  f"true; }} && cat > {w}/run.sh && "
                  f"(setsid nohup sh {w}/run.sh {int(quiet_seconds)} {int(every_seconds)} "
                  f"bash -lc {stop} > /dev/null 2>&1 < /dev/null & echo $! > {w}/pid) && "
                  "echo started")
        done = self.sh(script, timeout=60, stdin=_WATCHDOG.encode())
        if not done.ok or "started" not in done.stdout:
            raise RemoteError(f"could not start the watchdog: "
                              f"{(done.stderr or done.stdout)[:300]}")

    def contact(self) -> None:
        """Tell the watchdog the platform is still there."""
        if not self.sh("true", timeout=60).ok:
            raise RemoteError(f"cannot reach {self.host.ssh}")

    # ---- commands and jobs ----------------------------------------------------------

    def run(self, command: str, timeout: float) -> Completed:
        return self.sh(f"bash -lc {shlex.quote(command)}", timeout=timeout)

    def start_job(self, command: str, *, exclusive: bool = True) -> str:
        """Start ``command`` as a background job; returns its id. An ``exclusive`` job waits
        (``queued``) while another exclusive job runs, so runs on one GPU go one after
        another; on a Slurm host the scheduler's queue does that."""
        job = f"j{secrets.token_hex(4)}"
        d = f"{JOBS}/{job}"
        done = self.sh(f"mkdir -p {JOBS} && mkdir {d} && printf '%s' {shlex.quote(command)} > {d}/command && "
                       f"printf '%s' {int(exclusive)} > {d}/exclusive && echo made", timeout=60)
        if not done.ok or "made" not in done.stdout:
            raise RemoteError(f"could not start the job: {(done.stderr or done.stdout)[:500]}")
        self._launch(job, command, 0, exclusive)
        return job

    def resume(self, job: str) -> int:
        """Start a job that stopped (the machine was stopped, or it failed) again with the
        same command, ``TARLAB_RESUME`` set to how many times it was resumed; returns that
        number. The command picks up its checkpoints from ``TARLAB_CHECKPOINT_DIR``."""
        state = self.job(job, 0)
        if state["state"] in ("running", "queued"):
            raise RemoteError(f"job {job} is {state['state']}")
        if state["state"] == "finished" and state["exit_code"] == 0:
            raise RemoteError(f"job {job} finished successfully; nothing to resume")
        d = self._job_dir(job)
        done = self.sh(f"cat {d}/exclusive 2>/dev/null; echo; cat {d}/command", timeout=60)
        flag, sep, command = done.stdout.partition("\n")
        if not done.ok or not sep or not command.strip():
            raise RemoteError(f"could not read the saved command for {job}")
        n = int(str(state["resumes"])) + 1
        self._launch(job, command, n, flag.strip() != "0")
        return n

    def _launch(self, job: str, command: str, resumes: int, exclusive: bool) -> None:
        d, wd = f"{JOBS}/{job}", shlex.quote(self.workdir)
        ckpt = f"{wd}/checkpoints/{job}"
        lock = (f"exec 9> {wd}/.tarlab/gpu.lock && flock 9 || {{ echo 125 > {d}/exit; exit 125; }}\n"
                if exclusive and self.host.scheduler == "none" else "")
        script = (f"#!/bin/bash -l\ncd {wd}\nexport TARLAB_JOB_ID={job} TARLAB_CHECKPOINT_DIR={ckpt} "
                  f"TARLAB_RESUME={resumes}\nmkdir -p {ckpt}\n{lock}touch {d}/started\n"
                  f"(\n{command}\n)\nrc=$?\nprintf '%s' \"$rc\" > {d}/exit.tmp\n"
                  f"mv {d}/exit.tmp {d}/exit\nexit \"$rc\"\n")  # a subshell: `exit` in it
        if self.host.scheduler == "slurm":
            options = " ".join(shlex.quote(o) for o in self.host.slurm_options)
            run = (f"sbatch 8>&- --parsable --job-name=tarlab-{job} --output={d}/log "
                   f"--open-mode=append --chdir={wd} {options} {d}/run.sh > {d}/slurm_id "
                   f"&& echo started")
        else:
            run = (f"(setsid nohup bash -l {d}/run.sh 8>&- >> {d}/log 2>&1 < /dev/null & "
                   f"echo $! > {d}/pid) && echo started")
        prepare = ""
        if resumes:
            prepare = (f'test "$(cat {d}/resumes 2>/dev/null || echo 0)" = {resumes - 1} || '
                       '{ echo "another caller resumed this job" >&2; exit 1; }; '
                       f"echo {resumes} > {d}/resumes && rm -f {d}/exit {d}/started && "
                       f"echo '--- resumed ({resumes}) ---' >> {d}/log && ")
        # Polls must see either the previous attempt or the new scheduler handle.
        submit = (f"exec 8> {d}/submit.lock && flock 8 || exit 1; "
                  f"{prepare}cat > {d}/run.sh && {run}")
        done = self.sh(submit, timeout=60, stdin=script.encode())
        if not done.ok or "started" not in done.stdout:
            raise RemoteError(f"could not start the job: {(done.stderr or done.stdout)[:500]}")

    def job(self, job: str, tail: int = 60) -> dict[str, object]:
        d = self._job_dir(job)
        if self.host.scheduler == "slurm":
            alive = (f"id=$(cut -d';' -f1 {d}/slurm_id) || exit 1; "
                     's=$(LC_ALL=C squeue -h -j "$id" -o %T 2>&1) || '
                     'case "$s" in *"Invalid job id"*) s="";; *) echo "$s" >&2; exit 1;; esac; '
                     "case \"$s\" in PENDING|CONFIGURING|REQUEUED*) echo queued;; "
                     "RUNNING|COMPLETING|SUSPENDED) echo running;; *) echo stopped;; esac")
        else:
            alive = (f"if kill -0 \"$(cat {d}/pid 2>/dev/null)\" 2>/dev/null; then "
                     f"if test -f {d}/started; then echo running; else echo queued; fi; "
                     "else echo stopped; fi")
        done = self.sh(f"test -d {d} || {{ echo missing; exit 3; }}; "
                       f"exec 8> {d}/submit.lock && flock -s 8 || exit 1; "
                       f"if test -f {d}/exit; then echo \"exit $(cat {d}/exit)\"; "
                       f"else {alive}; fi; echo \"$(cat {d}/resumes 2>/dev/null || echo 0)\"; "
                       f"tail -n {int(tail)} {d}/log 2>/dev/null; true",
                       timeout=60)
        if done.code == 3:
            raise RemoteError(f"no job {job}")
        if not done.ok:
            raise RemoteError(f"could not query job {job}: {(done.stderr or done.stdout)[:300]}")
        first, _, rest = done.stdout.partition("\n")
        resumes, _, log = rest.partition("\n")
        state, _, code = first.partition(" ")
        return {"job": job, "state": "finished" if state == "exit" else state,
                "exit_code": int(code) if code.strip().lstrip("-").isdigit() else None,
                "resumes": int(resumes) if resumes.strip().isdigit() else 0,
                "log_tail": log if tail else ""}

    def kill(self, job: str) -> None:
        d = self._job_dir(job)
        if self.host.scheduler == "slurm":
            self.sh(f"scancel \"$(cat {d}/slurm_id 2>/dev/null)\" 2>/dev/null; true", timeout=60)
            return
        self.sh(f"pid=$(cat {d}/pid 2>/dev/null) && kill -TERM -- -$pid 2>/dev/null; "
                f"kill -TERM $pid 2>/dev/null; true", timeout=60)

    def unfinished(self) -> list[dict[str, object]]:
        """The jobs still running or queued, with their commands."""
        out: list[dict[str, object]] = []
        for j in self.jobs():
            state = self.job(j, 0)
            if state["state"] in ("running", "queued"):
                done = self.sh(f"cat {self._job_dir(j)}/command", timeout=60)
                out.append({"job": j, "state": state["state"], "command": done.stdout[:500]})
        return out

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

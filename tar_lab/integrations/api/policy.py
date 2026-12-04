"""What the API executor's tools may do; every decision is logged by the caller.

Commands run without a shell (no pipes, redirections or ``&&``), so the program and its
arguments are what gets checked:

- the program must be on the allow list (defaults below plus ``[policy] allow``); one given
  by path must lie inside the workspace (e.g. ``.venv/bin/python``), except the platform's
  own Python running its CLI (``<python> -m tar_lab.cli ...``), which the role guides use;
- the command line must not match a deny pattern (defaults plus ``[policy] deny``);
- absolute or ``..`` paths in arguments must stay inside the workspace (``/tmp`` and
  ``/dev/null`` excepted), and nothing may touch ``.git``.

This is a guard against mistakes, not a sandbox: an allowed ``python`` can still do
anything the user can. The kernel's git snapshots and time limits stay the backstop.
"""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ALLOW = frozenset({
    "python", "python3", "pip", "pip3", "uv", "pytest", "ruff", "mypy", "git",
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "sed", "awk", "sort", "uniq",
    "cut", "tr", "diff", "cmp", "mkdir", "cp", "mv", "rm", "touch", "echo", "printf",
    "du", "df", "stat", "file", "which", "date", "tar", "unzip", "gzip", "gunzip", "jq",
    "nvidia-smi", "latexmk", "pdflatex", "bibtex", "pdftotext", "pdfinfo", "pdffonts",
})
DEFAULT_DENY = (
    r"^git\s+(push|remote|config\s+--global|credential)",
    r"^pip3?\s+.*--(user|break-system-packages)",
    r"^rm\s+.*(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\s+(\.|\./?|\*)\s*$",
)
SHELL_TOKENS = frozenset({"|", "||", "&&", ";", ">", ">>", "<", "&", "2>", "2>&1"})
OUTSIDE_OK = ("/tmp", "/dev/null")


@dataclass(frozen=True)
class Policy:
    workspace: Path
    allow: frozenset[str] = DEFAULT_ALLOW
    deny: tuple[str, ...] = DEFAULT_DENY
    _deny: tuple[re.Pattern[str], ...] = field(init=False, repr=False, default=())

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", self.workspace.resolve())
        object.__setattr__(self, "_deny", tuple(re.compile(p) for p in self.deny))

    @classmethod
    def build(cls, workspace: Path, allow: Iterable[str] = (),
              deny: Iterable[str] = ()) -> Policy:
        return cls(workspace, DEFAULT_ALLOW | frozenset(allow), (*DEFAULT_DENY, *deny))

    def path(self, raw: str) -> Path:
        """``raw`` resolved inside the workspace; ``PermissionError`` otherwise."""
        p = Path(raw)
        resolved = (p if p.is_absolute() else self.workspace / p).resolve()
        if not resolved.is_relative_to(self.workspace):
            raise PermissionError(f"{raw}: outside the workspace")
        if ".git" in resolved.relative_to(self.workspace).parts:
            raise PermissionError(f"{raw}: .git is managed by the platform")
        return resolved

    def command(self, line: str) -> list[str]:
        """``line`` split into argv if allowed; ``PermissionError`` with the reason if not."""
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            raise PermissionError(f"cannot parse the command: {exc}") from exc
        if not argv:
            raise PermissionError("empty command")
        if bad := [t for t in argv if t in SHELL_TOKENS]:
            raise PermissionError(f"no shell: {' '.join(bad)} is not supported; run one "
                                  "program per call and use files instead of pipes")
        program = Path(argv[0]).name
        if program not in self.allow:
            raise PermissionError(f"`{program}` is not on the allowed command list")
        if "/" in argv[0]:
            platform_cli = (Path(argv[0]).resolve() == Path(sys.executable).resolve()
                            and argv[1:3] == ["-m", "tar_lab.cli"])
            if not platform_cli:
                self.path(argv[0])
        normalized = " ".join([program, *argv[1:]])
        for pattern in self._deny:
            if pattern.search(normalized):
                raise PermissionError(f"denied by rule {pattern.pattern!r}")
        for arg in argv[1:]:
            value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
            if value.startswith(("/", "../")) or value == ".." or "/../" in value:
                if any(value == ok or value.startswith(ok + "/") for ok in OUTSIDE_OK):
                    continue
                self.path(value)
            elif value == ".git" or value.startswith(".git/"):
                raise PermissionError(f"{value}: .git is managed by the platform")
        return argv

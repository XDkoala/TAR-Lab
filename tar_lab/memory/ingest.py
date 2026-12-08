"""Bring the user's own material into the research memory (``tarlab memory import``).

Material is text the user wrote or kept: notes, reports, papers (PDF through ``pdftotext``),
and code repositories, of which only what describes the work is read (README and docs,
configs, small result files, the file tree and the Git history), not the whole source. Files
that may hold credentials are skipped and secret-looking values are masked before anything
reaches a model. The main agent drafts entries (and additions to the user's profile) from
it; nothing is stored until the user accepts a draft (``Memory.accept_import``).
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage

from .recall import JsonModel
from .store import KINDS, Memory

TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst", ".tex", ".org", ".bib",
                           ".py", ".sh", ".yaml", ".yml", ".toml", ".json", ".jsonl", ".cfg",
                           ".ini", ".csv", ".tsv", ".log", ".ipynb"})
CONFIG_PATTERNS = ("*.yaml", "*.yml", "*.toml", "*.cfg", "*.ini", "requirements*.txt",
                   "environment*.yml", "Makefile", "*.json")
RESULT_DIRS = frozenset({"results", "outputs", "output", "logs", "runs", "eval", "reports",
                         "experiments"})
SKIP_DIRS = frozenset({".git", ".venv", "venv", "env", "node_modules", "__pycache__",
                       ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "build", "dist",
                       "wandb", "checkpoints", ".idea", ".vscode", "site-packages"})
# Files that hold credentials, never read.
SECRET_FILES = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*",
                "id_ed25519*", "*credential*", "*secret*", "*token*", ".netrc", ".npmrc",
                ".pypirc", "*.kdbx")
_SECRET_VALUE = re.compile(
    r"(?i)((?:api[_-]?key|secret|token|password|passwd|access[_-]?key)\s*[:=]\s*)"
    r"(['\"]?)[^\s'\"]{6,}\2"
    r"|\b(?:sk|pk|rk|ghp|gho|ghs|xox[abp])[-_][A-Za-z0-9_\-]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
PER_FILE = 15_000
TOTAL = 120_000
SMALL_RESULT = 50_000  # bytes; larger result files are listed, not read
TREE_LINES = 200
GIT_LOG = 80


@dataclass
class Material:
    """What an import reads: one text for the model, and every file it came from."""
    parts: list[str] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what was skipped or cut, and why
    size: int = 0

    @property
    def text(self) -> str:
        return "\n\n".join(self.parts)

    def add(self, label: str, text: str, path: Path | None = None) -> None:
        text = mask(text)
        if len(text) > PER_FILE:
            self.notes.append(f"{label}: cut to {PER_FILE} characters of {len(text)}")
            text = text[:PER_FILE] + "\n…"
        if self.size + len(text) > TOTAL:
            self.notes.append(f"{label}: left out (the import is limited to {TOTAL} "
                              "characters; import it on its own)")
            return
        self.size += len(text)
        self.parts.append(f"=== {label} ===\n{text}")
        if path is not None:
            self.files.append({"path": str(path), "sha256": _sha256(path),
                               "bytes": path.stat().st_size})


def mask(text: str) -> str:
    """``text`` with secret-looking values replaced by ``[masked]``."""
    def sub(m: re.Match[str]) -> str:
        return f"{m.group(1)}[masked]" if m.group(1) else "[masked]"
    return _SECRET_VALUE.sub(sub, text)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _secret(path: Path) -> bool:
    return any(fnmatch.fnmatch(path.name.lower(), p) for p in SECRET_FILES)


def _read(path: Path) -> str | None:
    """The text of ``path``, or None if it is not text this importer reads."""
    if path.suffix.lower() == ".pdf":
        if shutil.which("pdftotext") is None:
            return None
        run = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True,
                             text=True, timeout=120, check=False)
        return run.stdout if run.returncode == 0 else None
    if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in ("Makefile", "README"):
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def collect(paths: Sequence[Path]) -> Material:
    out = Material()
    for path in paths:
        path = path.expanduser().resolve()
        if path.is_dir():
            _directory(path, out)
        elif path.is_file():
            _file(path, str(path), out)
        else:
            out.notes.append(f"{path}: not found")
    return out


def _file(path: Path, label: str, out: Material) -> None:
    if _secret(path):
        out.notes.append(f"{label}: skipped (may hold credentials)")
        return
    text = _read(path)
    if text is None:
        why = ("PDF needs pdftotext (poppler)" if path.suffix.lower() == ".pdf"
               else "not a text format this importer reads")
        out.notes.append(f"{label}: skipped ({why})")
    elif text.strip():
        out.add(label, text, path)


def _walk(root: Path) -> list[Path]:
    found = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or (part.startswith(".") and part != ".github")
               for part in rel.parts[:-1]) or not p.is_file():
            continue
        found.append(p)
    return found


def _directory(root: Path, out: Material) -> None:
    """A repository or folder: the tree and Git history, then docs, configs and small
    results, in that order of importance."""
    files = _walk(root)
    tree = [str(p.relative_to(root)) for p in files if len(p.relative_to(root).parts) <= 3]
    more = f"\n… and {len(tree) - TREE_LINES} more" if len(tree) > TREE_LINES else ""
    out.add(f"{root} (file tree)", "\n".join(tree[:TREE_LINES]) + more)
    if (root / ".git").exists() and shutil.which("git"):
        log = subprocess.run(["git", "-C", str(root), "log", f"-n{GIT_LOG}", "--date=short",
                              "--format=%h %ad %s"], capture_output=True, text=True,
                             timeout=60, check=False)
        if log.returncode == 0 and log.stdout.strip():
            out.add(f"{root} (git log)", log.stdout)

    def rel(p: Path) -> Path:
        return p.relative_to(root)

    docs = [p for p in files if p.suffix.lower() in (".md", ".markdown", ".rst", ".txt", ".tex",
                                                       ".pdf", ".org")
            and not fnmatch.fnmatch(p.name.lower(), "requirements*.txt")
            and len(rel(p).parts) <= 4]
    docs.sort(key=lambda p: (not p.name.lower().startswith("readme"), len(rel(p).parts),
                             str(rel(p))))
    configs = [p for p in files if len(rel(p).parts) <= 3 and p not in docs
               and any(fnmatch.fnmatch(p.name, pat) for pat in CONFIG_PATTERNS)
               and not RESULT_DIRS & set(rel(p).parts[:-1])
               and p.stat().st_size <= SMALL_RESULT]
    results = [p for p in files if RESULT_DIRS & set(rel(p).parts[:-1]) and p not in docs
               and p.suffix.lower() in (".json", ".csv", ".tsv", ".txt", ".log", ".md", ".yaml",
                                        ".yml", ".jsonl")]
    for p in [*docs, *configs]:
        _file(p, str(rel(p)), out)
    big = []
    for p in results:
        if p.stat().st_size > SMALL_RESULT:
            big.append(f"{rel(p)} ({p.stat().st_size} bytes)")
        else:
            _file(p, str(rel(p)), out)
    if big:
        out.add(f"{root} (result files too large to read)", "\n".join(big[:100]))


_ENTRY = {"type": "object", "additionalProperties": False,
          "required": ["kind", "title", "text", "tags", "evidence"],
          "properties": {"kind": {"type": "string", "enum": list(KINDS)},
                         "title": {"type": "string"}, "text": {"type": "string"},
                         "tags": {"type": "array", "items": {"type": "string"}},
                         "evidence": {"type": "array", "items": {"type": "string"}}}}
IMPORT_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["memories", "profile_notes"],
    "properties": {"memories": {"type": "array", "items": _ENTRY},
                   "profile_notes": {"type": "string"}}}


def prompt(material: Material, profile: str, note: str, language: str) -> str:
    skipped = "\n".join(f"- {n}" for n in material.notes) or "- (nothing)"
    return f"""\
You curate a researcher's memory for an autonomous research platform. Later projects of this
researcher search it when they choose a topic, design experiments and review plans, so an
entry must help a later project decide or avoid something.

The researcher's note on this material: {note or "(none)"}

Their current research profile:
<profile>
{profile or "(empty)"}
</profile>

The material (files, a repository's tree, history, docs, configs and results):
<material>
{material.text}
</material>

Left out of the material:
{skipped}

Write the memory entries this material supports, each about one thing:
- kinds: "decision" (a choice and why), "failure" (what did not work and the likely cause),
  "negative_result" (an effect that was looked for and not found, with the numbers),
  "baseline" (a baseline or codebase with its source and license), "config" (a reusable
  setup, hyperparameters, environment or script, with the path), "literature" (papers that
  matter for this line of work, with what they show), "review" (feedback received), "lesson"
  (a pitfall or practice that worked).
- `text`: the specifics a later project needs (numbers, settings, paths, the reason), in a
  few sentences. Only what the material shows; do not guess results or add advice of your
  own. Say when something is uncertain or unfinished.
- `tags`: 4-10 keywords in BOTH English and Chinese, with synonyms and the method, task,
  dataset and environment names (e.g. "world model", "世界模型", "model-based RL", "MiniGrid").
- `evidence`: the file paths (as labelled in the material) the entry rests on.
- Write `title` and `text` in {language}.
Do not repeat what the profile already says.

`profile_notes`: what this material adds to the researcher's profile (research directions,
methods and tools they use, compute and data they have, venues, directions given up and
why), as short Markdown bullet points in {language}; empty if nothing."""


def draft(model: JsonModel, memory: Memory, paths: Sequence[Path], *, note: str = "",
          language: str = "Chinese", log_dir: Path) -> tuple[str, Usage]:
    """Read ``paths``, have ``model`` draft entries and record them for the user; returns
    the import id and the model's usage."""
    material = collect(paths)
    if not material.parts:
        raise ValueError("nothing readable in the given paths: "
                         + "; ".join(material.notes or ["(empty)"]))
    log_dir.mkdir(parents=True, exist_ok=True)
    data, usage = model.ask(prompt(material, memory.profile(), note, language), IMPORT_SCHEMA,
                            cwd=log_dir, log_dir=log_dir)
    drafts = [d for d in data["memories"] if d.get("kind") in KINDS
              and str(d.get("title", "")).strip() and str(d.get("text", "")).strip()]
    title = note.strip() or ", ".join(p.expanduser().name for p in paths)
    import_id = memory.record_import(
        material.text, material.files, material.notes, drafts,
        str(data.get("profile_notes", "")), title=title[:200],
        paths=[str(p.expanduser().resolve()) for p in paths])
    return import_id, usage

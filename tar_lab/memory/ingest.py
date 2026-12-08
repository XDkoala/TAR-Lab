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
import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage

from .recall import JsonModel
from .store import KINDS, Memory

TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst", ".tex", ".org", ".bib",
                           ".py", ".sh", ".yaml", ".yml", ".toml", ".json", ".jsonl", ".cfg",
                           ".ini", ".csv", ".tsv", ".log", ".ipynb"})
DOC_SUFFIXES = frozenset({".md", ".markdown", ".rst", ".txt", ".tex", ".org", ".pdf"})
DATA_SUFFIXES = frozenset({".json", ".csv", ".tsv", ".yaml", ".yml", ".toml"})
CONFIG_PATTERNS = ("*.yaml", "*.yml", "*.toml", "*.cfg", "*.ini", "requirements*.txt",
                   "environment*.yml", "Makefile", "pyproject.toml")
# A file whose name says it summarises results, in English or Chinese.
SUMMARY_WORDS = ("summary", "summar", "table", "metric", "result", "final", "report", "overview",
                 "汇总", "总结", "结果", "表", "指标", "统计")
SKIP_DIRS = frozenset({".git", ".venv", "venv", "env", "node_modules", "__pycache__",
                       ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "build", "dist",
                       "wandb", "checkpoints", ".idea", ".vscode", "site-packages"})
# Files that hold credentials, never read.
SECRET_FILES = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*",
                "id_ed25519*", "*credential*", "*secret*", "*token*", ".netrc", ".npmrc",
                ".pypirc", "*.kdbx")
_WORDS = (r"api[_-]?key|apikey|secret|token|passw(?:or)?d|passwd|pwd|access[_-]?key|"
          r"private[_-]?key|auth|authorization|credentials?")
# A secret word as a whole part of a name: `hf_token`, `API_KEY`, `authToken`, not
# `tokenizer` or `author`.
_SECRET_WORD = (r"(?:(?<![A-Za-z])(?i:" + _WORDS + r")(?![a-z])"
                r"|(?<=[a-z0-9])(?:Token|Secret|Passw(?:or)?d|ApiKey|AccessKey|PrivateKey|Auth|"
                r"Credentials?)(?![a-z]))")
# Masked wherever they appear: `name = value` with the name quoted or not and the value quoted
# (spaces allowed) or bare; `key=` keyword arguments; bearer and basic credentials; passwords
# in URLs; well-known token prefixes; JWTs; private keys.
_SECRETS = [
    # First, so `Authorization: Bearer <token>` masks the token, not the word Bearer. Outside
    # an Authorization header only a value with a digit counts, so prose ("token embeddings",
    # "Basic authentication") is kept.
    (re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)"
                r"[A-Za-z0-9._~+/=-]{8,}"), r"\1[masked]"),
    (re.compile(r"(?i)\b(bearer|basic|token)\s+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,}"),
     r"\1 [masked]"),
    (re.compile(r"((?<![\w-])[\"']?[\w.-]*?" + _SECRET_WORD + r"[\w.-]*[\"']?\s*[:=]\s*)"
                r"(?:\"[^\"\n]{4,}\"|'[^'\n]{4,}'"
                r"|(?!\[masked\]|(?i:bearer|basic|token)\s)[^\s,;'\"})\]]{6,})"), r"\1[masked]"),
    (re.compile(r"(?i)(\bkey\s*=\s*)(?:\"[^\"\n]{6,}\"|'[^'\n]{6,}'|[^\s,;)'\"]{6,})"), r"\1[masked]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@"), r"\1[masked]@"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|glpat|hf|xox[abprs])[-_][A-Za-z0-9_\-]{16,}"
                r"|\bAIza[0-9A-Za-z_\-]{30,}|\bAKIA[0-9A-Z]{16}\b"
                r"|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), "[masked]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[masked]"),
]
# On a line that names a secret, long random strings are masked too; elsewhere a long hex
# string is a checksum or commit id and is kept (they are evidence).
_SECRET_LINE = re.compile(_SECRET_WORD + r"|(?<![A-Za-z])(?i:key)(?![a-z])")
_LONG_RANDOM = re.compile(r"(?<![\w/+=-])[A-Za-z0-9+/_=-]{32,}(?![\w/+=-])")
DOC_LIMIT = 40_000  # characters of one document (a paper, a report)
DATA_LIMIT = 8_000  # characters of one data or config file
TOTAL = 120_000
SMALL_DATA = 50_000  # bytes; larger data files are listed, not read
# A directory holding more than this many files (per-task results, logs) is bulk output: the
# tree summarises it and one file is shown as a sample. So is a file name found in at least
# REPEATED directories (the same summary written by every run): the shallowest copy is read.
BULK = 8
REPEATED = 3
# A bulk directory's README or summary files (by their own name) are read, while it has at
# most this many; more such names are per-run output like the rest.
BULK_SUMMARIES = 2
SHALLOW = 3  # documents this deep or shallower are read before summaries and configs
TREE_BULK = 12  # bulk directories listed in the tree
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

    def add(self, label: str, text: str, path: Path | None = None,
            limit: int = DATA_LIMIT, name: str = "") -> None:
        text = mask(text)
        if len(text) > limit:
            self.notes.append(f"{label}: cut to {limit} characters of {len(text)}")
            text = text[:limit] + "\n…"
        if self.size + len(text) > TOTAL:
            self.notes.append(f"{label}: left out (the import is limited to {TOTAL} "
                              "characters; import it on its own)")
            return
        self.size += len(text)
        self.parts.append(f"=== {label} ===\n{text}")
        if path is not None:
            self.files.append({"path": str(path), "label": name or label,
                               "sha256": _sha256(path), "bytes": path.stat().st_size})


def mask(text: str) -> str:
    """``text`` with secret-looking values replaced by ``[masked]``."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return "\n".join(_LONG_RANDOM.sub("[masked]", line) if _SECRET_LINE.search(line) else line
                     for line in text.split("\n"))


def _notebook(text: str) -> str | None:
    """A Jupyter notebook as its cells' source, without outputs (which often print
    environment variables and tokens)."""
    try:
        cells = json.loads(text).get("cells", [])
    except (json.JSONDecodeError, AttributeError):
        return None
    out = []
    for cell in cells:
        source = cell.get("source", "")
        out.append(f"# [{cell.get('cell_type', 'cell')}]\n"
                   + ("".join(source) if isinstance(source, list) else str(source)))
    return "\n\n".join(out)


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
        data = path.read_bytes()
    except OSError:
        return None
    for encoding in ("utf-8-sig", "gb18030"):  # GB18030: files written on Chinese Windows
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        return _notebook(text) if path.suffix.lower() == ".ipynb" else text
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


def _file(path: Path, label: str, out: Material, limit: int = DATA_LIMIT,
          name: str = "") -> None:
    if _secret(path):
        out.notes.append(f"{label}: skipped (may hold credentials)")
        return
    text = _read(path)
    if text is None:
        why = ("PDF needs pdftotext (poppler)" if path.suffix.lower() == ".pdf"
               else "not a text format this importer reads")
        out.notes.append(f"{label}: skipped ({why})")
    elif text.strip():
        out.add(label, text, path, limit, name)


def _walk(root: Path) -> list[Path]:
    found = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or (part.startswith(".") and part != ".github")
               for part in rel.parts[:-1]) or not p.is_file():
            continue
        found.append(p)
    return found


def _tree(root: Path, files: Sequence[Path], bulk: set[Path]) -> str:
    """The files, with each bulk directory as one line (how many files, a few names)."""
    lines: list[str] = []
    shown: set[Path] = set()
    for p in files:
        rel = p.relative_to(root)
        parent = p.parent
        if parent in bulk:
            if parent not in shown:
                shown.add(parent)
                if len(shown) > TREE_BULK:
                    continue
                names = sorted(q.name for q in parent.iterdir() if q.is_file())
                lines.append(f"{parent.relative_to(root)}/ ({len(names)} files, e.g. "
                             f"{', '.join(names[:3])})")
        elif len(rel.parts) <= 5:
            lines.append(str(rel))
    if len(shown) > TREE_BULK:
        lines.append(f"… and {len(shown) - TREE_BULK} more directories of that kind")
    more = f"\n… and {len(lines) - TREE_LINES} more" if len(lines) > TREE_LINES else ""
    return "\n".join(lines[:TREE_LINES]) + more


def _directory(root: Path, out: Material) -> None:
    """A repository or folder: the tree and Git history, then documents, files that
    summarise results, configs, other small data, and one sample of each kind of bulk output,
    in that order of importance. Source code is listed in the tree, not read."""
    files = _walk(root)
    counts: dict[Path, int] = {}
    for p in files:
        counts[p.parent] = counts.get(p.parent, 0) + 1
    bulk = {d for d, n in counts.items() if n > BULK}
    out.add(f"{root} (file tree)", _tree(root, files, bulk), limit=DOC_LIMIT)
    if (root / ".git").exists() and shutil.which("git"):
        log = subprocess.run(["git", "-C", str(root), "log", f"-n{GIT_LOG}", "--date=short",
                              "--format=%h %ad %s"], capture_output=True, text=True,
                             timeout=60, check=False)
        if log.returncode == 0 and log.stdout.strip():
            out.add(f"{root} (git log)", log.stdout)

    def rel(p: Path) -> str:
        return str(p.relative_to(root))

    def summary(p: Path) -> bool:
        name = p.stem.lower() + " " + p.parent.name.lower()
        return any(w in name for w in SUMMARY_WORDS)

    def depth(p: Path) -> int:
        return len(p.relative_to(root).parts)

    standouts: dict[Path, list[Path]] = {}
    for p in files:
        if p.parent in bulk and p.suffix.lower() in DATA_SUFFIXES | DOC_SUFFIXES and (
                p.name.lower().startswith("readme")
                or any(w in p.stem.lower() for w in SUMMARY_WORDS)):
            standouts.setdefault(p.parent, []).append(p)
    lifted = {p for ps in standouts.values() if len(ps) <= BULK_SUMMARIES for p in ps}
    places: dict[str, list[Path]] = {}
    for p in files:
        if p.parent not in bulk or p in lifted:
            places.setdefault(p.name, []).append(p)
    repeated = {name: sorted(ps, key=lambda p: (depth(p), rel(p)))
                for name, ps in places.items() if len({p.parent for p in ps}) >= REPEATED}
    normal = sorted((p for p in files if (p.parent not in bulk or p in lifted)
                     and (p.name not in repeated or repeated[p.name][0] == p)),
                    key=lambda p: (not p.name.lower().startswith("readme"), depth(p), rel(p)))
    docs = [p for p in normal if p.suffix.lower() in DOC_SUFFIXES
            and not fnmatch.fnmatch(p.name.lower(), "requirements*.txt")]
    data = [p for p in normal if p.suffix.lower() in DATA_SUFFIXES and p not in docs]
    summaries = [p for p in data if summary(p)]
    configs = [p for p in normal if p not in docs and p not in summaries
               and any(fnmatch.fnmatch(p.name, pat) for pat in CONFIG_PATTERNS)]
    other = [p for p in data if p not in summaries and p not in configs]
    if repeated:
        out.add(f"{root} (files repeated across directories; the shallowest copy is read)",
                "\n".join(f"{name}: {len(ps)} copies, e.g. {rel(ps[0])}"
                          for name, ps in sorted(repeated.items())))
    big: list[str] = []
    shallow = [p for p in docs if depth(p) <= SHALLOW]
    for group, limit in ((shallow, DOC_LIMIT), (summaries, DATA_LIMIT), (configs, DATA_LIMIT),
                         ([p for p in docs if p not in shallow], DOC_LIMIT),
                         (other, DATA_LIMIT)):
        for p in group:
            if p.suffix.lower() != ".pdf" and p.suffix.lower() not in DOC_SUFFIXES \
                    and p.stat().st_size > SMALL_DATA:
                big.append(f"{rel(p)} ({p.stat().st_size} bytes)")
            else:
                _file(p, rel(p), out, limit)
    samples: dict[tuple[str, ...], Path] = {}
    for d in sorted(bulk):
        sample = next((p for p in sorted(d.iterdir()) if p.is_file() and p not in lifted
                       and p.suffix.lower() in TEXT_SUFFIXES and p.stat().st_size <= SMALL_DATA),
                      None)
        kind = tuple(sorted({q.suffix.lower() for q in d.iterdir() if q.is_file()}))
        if sample is not None and kind not in samples:  # one sample per kind of output
            samples[kind] = sample
            _file(sample, f"{rel(sample)} (sample of {counts[d]} files in {rel(d)}/)", out,
                  DATA_LIMIT // 2, rel(sample))
    if big:
        out.add(f"{root} (data files too large to read)", "\n".join(big[:100]))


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
    notes = material.notes
    skipped = "\n".join(f"- {n}" for n in notes[:20]) or "- (nothing)"
    if len(notes) > 20:
        skipped += f"\n- … and {len(notes) - 20} more files"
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
        paths=[str(p.expanduser().resolve()) for p in paths],
        meta={"model": str(getattr(model, "model", "")), "usage": asdict(usage)})
    return import_id, usage

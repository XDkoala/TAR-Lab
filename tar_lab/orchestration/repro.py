"""A reproducibility package for a project (``tarlab repro``).

``pack`` copies what someone else needs to check the project's final numbers: the workspace
(code, configs, the sealed evaluation, results, the paper), a manifest with every file's
hash, what the ledger says about the sealed final evaluation, and the protocol as written.
Files that are too large or may hold credentials are left out and named with their hashes,
so they can be fetched separately and still checked. The ledger itself is not copied: it
holds the user's conversations.

``verify`` recomputes the hashes. ``rerun`` runs a command that the protocol contains, in a
copy of the package, and compares the numbers in ``results/final`` with the packaged ones.
A match shows that the code and data in the package reproduce the numbers on this machine;
it cannot show that the original run was honest.
"""

from __future__ import annotations

import json
import math
import os
import platform
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from tar_lab.core import seal
from tar_lab.core.charter import Charter
from tar_lab.core.ledger import Ledger
from tar_lab.memory.ingest import SKIP_DIRS, _secret

from .kernel import Project

MANIFEST = "MANIFEST.json"
RECIPE = "eval/final/reproduction.json"
ENV_FILES = ("requirements*.txt", "pyproject.toml", "uv.lock", "poetry.lock", "environment.yml",
             "environment.yaml", "Pipfile.lock", "setup.py", "setup.cfg", "Dockerfile")


def _walk(ws: Path, sealed: set[str]) -> list[str]:
    """Workspace files to pack: everything readable, and sealed files wherever they are;
    the copies inherited from parent projects stay out (their summaries are kept)."""
    out = set(sealed)
    for top, dirs, files in os.walk(ws):
        rel = Path(top).relative_to(ws)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (
            d == "workspace" and rel.parts[:2] == ("inputs", "parents")))
        out.update((rel / f).as_posix() for f in files if not (Path(top) / f).is_symlink())
    return sorted(out)


def _relative(ws: Path, name: str) -> Path:
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts or not (ws / path).resolve().is_relative_to(ws.resolve()):
        raise ValueError(f"expected a workspace-relative file: {name!r}")
    return ws / path


def recipe(ws: Path, required: bool = False) -> dict[str, Any]:
    path = ws / RECIPE
    if not path.exists() and not required:
        return {}
    if not path.is_file():
        raise ValueError(f"portable reproduction needs {RECIPE}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError("invalid reproduction recipe")
    command = data.get("command")
    protocol = ws / seal.PROTOCOL
    if not isinstance(command, str) or not command.strip() or not protocol.is_file() or command not in protocol.read_text():
        raise ValueError("reproduction command must appear in the sealed protocol")
    lock = data.get("environment_lock")
    if not isinstance(lock, str) or not _relative(ws, lock).is_file():
        raise ValueError("supply an existing environment_lock")
    datasets = data.get("datasets")
    if not isinstance(datasets, list) or (not datasets and not data.get("data_generation")):
        raise ValueError("list datasets with source, path and sha256, or document data_generation")
    for item in datasets:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                 for k in ("source", "path", "sha256")):
            raise ValueError("invalid dataset record")
        file = _relative(ws, item["path"])
        if _secret(file) or not file.is_file() or seal._sha256(file) != item["sha256"]:
            raise ValueError(f"dataset missing or hash mismatch: {item['path']}")
    return data


def pack(root: Path, out: Path, *, max_file_mb: float = 100, portable: bool = False) -> dict[str, Any]:
    """Write the package for the project at ``root`` into the new directory ``out`` and
    return its manifest."""
    project = Project(root)
    if not project.ledger_path.is_file():
        raise ValueError(f"{root} is not a project (no ledger.sqlite)")
    out = out.expanduser().resolve()
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"{out} exists and is not empty")
    if out.is_relative_to(project.workspace):
        raise ValueError("write the package outside the project's workspace")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        staging = Path(tmp) / "package"
        result = _pack(project, staging, max_file_mb, portable)
        staging.rename(out)
        return result


def pack_on_finish(project: Project, decision_seq: int) -> str | None:
    """Publish one package per approved submission with final evaluation results."""
    ws = project.workspace
    if not (ws / seal.PROTOCOL).is_file() or not (ws / seal.RESULTS_DIR).is_dir():
        return None
    rel = f"artifacts/reproduction-{decision_seq}"
    target = project.root / rel
    if not target.exists():
        pack(project.root, target)
    if not verify(target)["ok"]:
        raise ValueError(f"reproduction package failed verification: {target}")
    return rel


def _pack(project: Project, out: Path, max_file_mb: float, portable: bool) -> dict[str, Any]:
    out.mkdir()
    ledger = Ledger(project.ledger_path)
    try:
        events, orders = ledger.events(), ledger.orders()
    finally:
        ledger.close()
    ws = project.workspace
    reproduction = recipe(ws, required=portable)
    sealed = set(seal.sealed_files(ws))
    limit = int(max_file_mb * (1 << 20))
    files: list[dict[str, Any]] = []
    left_out: list[dict[str, Any]] = []
    for rel in _walk(ws, sealed):
        path = _relative(ws, rel)
        size, digest = path.stat().st_size, seal._sha256(path)
        why = ("may hold credentials" if _secret(path) else
               f"larger than {max_file_mb:g} MB" if size > limit else "")
        if why:
            left_out.append({"path": rel, "bytes": size, "why": why,
                             **({} if "credentials" in why else {"sha256": digest})})
            continue
        dest = out / "workspace" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
        files.append({"path": rel, "bytes": size, "sha256": digest})
    if reproduction:
        packed_paths = {f["path"] for f in files}
        required = {RECIPE, seal.PROTOCOL, reproduction["environment_lock"]}
        if missing := required - packed_paths:
            raise ValueError("required recipe or environment file omitted: " + ", ".join(sorted(missing)))
    charters = [e for e in events if e.kind in ("project.charter", "project.charter_changed", "project.revision")]
    charter = Charter.from_dict(charters[-1].payload["charter"]) if charters else None
    verified = {e.payload["seal_seq"]: e.payload for e in events if e.kind == "eval.verified"}
    runs = []
    for e in (e for e in events if e.kind == "eval.sealed"):
        check = verified.get(e.seq)
        runs.append({"order": e.order_id, "sealed_at": e.ts.isoformat(timespec="seconds"),
                     "sealed_files": e.payload["files"],
                     "ended": None if check is None else check.get("order_status"),
                     "changed_during_the_run": None if check is None else check["changed"]})
    manifest = {
        "project": charter.title if charter else "", "goal": charter.goal if charter else "",
        "reproduction": reproduction,
        "packed": datetime.now(UTC).isoformat(timespec="seconds"),
        "tar_lab": metadata.version("tar-lab"),
        "packed_on": {"os": f"{platform.system()} {platform.release()}",
                      "python": platform.python_version()},
        "environment_files": sorted(f["path"] for f in files if any(
            Path(f["path"]).match(p) for p in ENV_FILES)),
        "protocol": seal.PROTOCOL if (ws / seal.PROTOCOL).is_file() else None,
        "sealed_final_evaluations": runs,
        "final_results": sorted(f["path"] for f in files
                                if f["path"].startswith(seal.RESULTS_DIR + "/")),
        "orders": [{"id": oid, "role": st.order.role, "status": st.status,
                    "model": str(st.order.params.get("recorded_model", "")),
                    "summary": st.result.summary[:500] if st.result else ""}
                   for oid, st in orders.items()],
        "files": files, "left_out": left_out}
    (out / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                encoding="utf-8")
    (out / "REPRODUCE.md").write_text(_readme(manifest, ws), encoding="utf-8")
    return manifest


def _readme(manifest: dict[str, Any], ws: Path) -> str:
    protocol = (ws / seal.PROTOCOL).read_text(encoding="utf-8").strip() \
        if manifest["protocol"] else ""
    runs = manifest["sealed_final_evaluations"]
    state = ("No sealed final evaluation is recorded in the project's ledger." if not runs else
             "\n".join(
                 f"- order {r['order']}, sealed {r['sealed_at']}: "
                 + ("still running when packed" if r["changed_during_the_run"] is None else
                    "sealed files unchanged during the run" if not r["changed_during_the_run"]
                    else "sealed files CHANGED during the run: "
                         + ", ".join(r["changed_during_the_run"][:10])) for r in runs))
    left = "\n".join(f"- `{f['path']}` ({f['bytes']} bytes): {f['why']}"
                     + (f"; sha256 {f['sha256']}" if f.get("sha256") else "")
                     for f in manifest["left_out"]) or "- nothing"
    env = ", ".join(f"`{p}`" for p in manifest["environment_files"]) or \
        "none found in the workspace; see the protocol and reports"
    return f"""# Reproducing: {manifest['project'] or 'project'}

Packed {manifest['packed']} with TAR-Lab {manifest['tar_lab']} on \
{manifest['packed_on']['os']}, Python {manifest['packed_on']['python']}.

- `workspace/`: the project's code, configs, sealed evaluation, results and paper.
- `{MANIFEST}`: every file's SHA-256, what was left out, the work orders, and what the
  project's ledger recorded about the sealed final evaluation.

## Check the package

    tarlab repro verify <this directory>

## Sealed final evaluation (from the ledger)

{state}

## Run it again

Environment files: {env}.
The protocol, as sealed (`workspace/{seal.PROTOCOL}`):

{protocol or '(no protocol file)'}

Run a command the protocol contains in a copy of the package and compare the numbers in
`{seal.RESULTS_DIR}/` with the packaged ones:

    tarlab repro rerun <this directory> <work directory> --command "<command from the protocol>"

A match shows the packaged code and data give these numbers on your machine. It cannot show
that the original run was honest; the ledger's record of the sealed files is above.

## Left out of the package

{left}
"""


def verify(pack_dir: Path) -> dict[str, Any]:
    """Compare the package's files with its manifest: ``changed``, ``missing`` and ``extra``
    paths, and ``ok``."""
    pack_dir = pack_dir.expanduser().resolve()
    try:
        manifest = json.loads((pack_dir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{pack_dir} is not a reproducibility package: {exc}") from exc
    ws = pack_dir / "workspace"
    listed = {f["path"]: f["sha256"] for f in manifest["files"]}
    missing = sorted(p for p in listed if not (ws / p).is_file())
    changed = sorted(p for p, digest in listed.items()
                     if (ws / p).is_file() and seal._sha256(ws / p) != digest)
    extra = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*")
                   if p.is_file() and p.relative_to(ws).as_posix() not in listed) \
        if ws.is_dir() else []
    return {"ok": not (missing or changed or extra), "files": len(listed), "missing": missing,
            "changed": changed, "extra": extra, "manifest": manifest}


def _numbers(value: Any, at: str = "") -> dict[str, float]:
    if isinstance(value, bool):
        return {}
    if isinstance(value, int | float):
        return {at or ".": float(value)}
    if isinstance(value, dict):
        return {k: v for key, item in value.items()
                for k, v in _numbers(item, f"{at}.{key}" if at else str(key)).items()}
    if isinstance(value, list):
        return {k: v for i, item in enumerate(value)
                for k, v in _numbers(item, f"{at}[{i}]").items()}
    return {}


def compare(original: Path, again: Path, *, rtol: float = 1e-6,
            atol: float = 1e-9) -> dict[str, Any]:
    """Compare two ``results/final`` trees: numbers in JSON files within tolerance, other
    files by content."""
    def tree(base: Path) -> dict[str, Path]:
        return {p.relative_to(base).as_posix(): p for p in sorted(base.rglob("*"))
                if p.is_file()} if base.is_dir() else {}

    a, b = tree(original), tree(again)
    differences, compared, other = [], 0, []
    for rel in sorted(set(a) & set(b)):
        try:
            x = _numbers(json.loads(a[rel].read_text(encoding="utf-8")))
            y = _numbers(json.loads(b[rel].read_text(encoding="utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if a[rel].read_bytes() != b[rel].read_bytes():
                other.append(rel)
            continue
        for key in sorted(set(x) | set(y)):
            compared += 1
            p, q = x.get(key), y.get(key)
            if p is None or q is None or not (math.isclose(p, q, rel_tol=rtol, abs_tol=atol)
                                              or (math.isnan(p) and math.isnan(q))):
                differences.append({"file": rel, "key": key, "original": p, "rerun": q})
    return {"numbers_compared": compared, "differences": differences,
            "files_that_differ_but_are_not_json": other,
            "missing_in_rerun": sorted(set(a) - set(b)),
            "new_in_rerun": sorted(set(b) - set(a)),
            "match": compared > 0 and not differences and not other and set(a) == set(b)}


def rerun(pack_dir: Path, workdir: Path, command: str | None = None, *, data_dir: Path | None = None, rtol: float = 1e-6,
          timeout: float | None = None) -> dict[str, Any]:
    """Run ``command`` (which the packaged protocol must contain) in a copy of the package's
    workspace at ``workdir`` and compare the new ``results/final`` with the packaged one."""
    checked = verify(pack_dir)
    if not checked["ok"]:
        raise ValueError("the package does not match its manifest; run `tarlab repro verify`")
    ws = pack_dir.expanduser().resolve() / "workspace"
    protocol = ws / seal.PROTOCOL
    text = protocol.read_text(encoding="utf-8") if protocol.is_file() else ""
    reproduction = checked["manifest"].get("reproduction", {})
    if reproduction and json.loads((ws / RECIPE).read_text()) != reproduction:
        raise ValueError("the manifest reproduction recipe differs from the packaged file")
    command = command or reproduction.get("command")
    if not command or not command.strip() or " ".join(command.split()) not in " ".join(text.split()):
        raise ValueError(f"the command is not in the packaged protocol ({seal.PROTOCOL}); "
                         "copy it from there as written")
    workdir = workdir.expanduser().resolve()
    if workdir.is_relative_to(pack_dir.expanduser().resolve()):
        raise ValueError("rerun outside the original package")
    if workdir.exists() and any(workdir.iterdir()):
        raise ValueError(f"{workdir} exists and is not empty")
    to_restore = []
    for item in reproduction.get("datasets", []):
        dst = _relative(ws, item["path"])
        if not dst.is_file() and data_dir is not None:
            src = _relative(data_dir, item["path"])
            if src.is_file() and seal._sha256(src) == item["sha256"]:
                to_restore.append((src, _relative(workdir, item["path"])))
                continue
        if not dst.is_file() or seal._sha256(dst) != item["sha256"]:
            raise ValueError(f"restore dataset {item['path']} from {item['source']} using --data-dir")
    shutil.copytree(ws, workdir, dirs_exist_ok=True)
    for src, target in to_restore:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    shutil.rmtree(workdir / seal.RESULTS_DIR, ignore_errors=True)
    before = seal.fingerprint(workdir)
    log = workdir / "repro_rerun.log"
    with log.open("w", encoding="utf-8") as out:
        try:
            code = subprocess.run(["bash", "-c", command], cwd=workdir, stdout=out,
                                  stderr=subprocess.STDOUT, timeout=timeout,
                                  check=False).returncode
        except subprocess.TimeoutExpired:
            out.write(f"\n[tarlab] timed out after {timeout:.0f}s\n")
            code = 124
    touched = seal.changes(before, workdir)
    result = compare(ws / seal.RESULTS_DIR, workdir / seal.RESULTS_DIR, rtol=rtol)
    result["match"] = result["match"] and code == 0 and not touched
    return {"returncode": code, "log": str(log), "sealed_files_changed_by_the_rerun": touched, **result}

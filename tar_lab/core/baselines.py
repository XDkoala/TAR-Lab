"""Where every baseline comes from (``eval/final/baselines.toml``, ``tarlab baselines check``).

Baselines should be the official implementation or an established library, pinned to an
exact commit or version; a reimplementation needs a reason and a parity check against
published numbers or the official code. The manifest sits in ``eval/final/`` so it is
frozen with the evaluation and sealing requires it (:func:`tar_lab.core.seal.problems`)::

    [[baseline]]
    name = "DreamerV3"
    source = "official"                       # official | library | reimplementation
    repo = "https://github.com/danijar/dreamerv3"
    commit = "<40-hex commit>"
    license = "MIT"

    [[baseline]]
    name = "PPO"
    source = "library"
    package = "stable-baselines3"             # PyPI name
    version = "2.3.2"                         # exact version
    license = "MIT"

    [[baseline]]
    name = "IRIS (small)"
    source = "reimplementation"
    follows = "https://github.com/eloialonso/iris"   # paper or code it reproduces
    reason = "the official code needs 24 GB; this is a 6 GB port of its world model"
    parity = "reports/parity_iris.md"         # evidence it matches the original

A study with no external baseline (e.g. ablations of one method only) writes
``none = "<why>"`` instead. ``--online`` checks GitHub repositories, commits and licences and
PyPI releases.
"""

from __future__ import annotations

import asyncio
import os
import re
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import httpx2

MANIFEST = "eval/final/baselines.toml"
SOURCES = ("official", "library", "reimplementation")
REQUIRED = {"official": ("repo", "commit", "license"),
            "library": ("package", "version", "license"),
            "reimplementation": ("follows", "reason", "parity")}
_COMMIT = re.compile(r"[0-9a-f]{40}")
_GITHUB = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
_EXACT_VERSION = re.compile(r"[0-9][0-9A-Za-z.+!-]*")

Fetch = Callable[[str, Mapping[str, str]], Awaitable[tuple[int, Any]]]


def load(workspace: Path) -> dict[str, Any] | None:
    path = workspace / MANIFEST
    if not path.is_file():
        return None
    return tomllib.loads(path.read_text(encoding="utf-8"))


def problems(workspace: Path) -> list[str]:
    """Why the baseline manifest is not acceptable (empty when it is)."""
    try:
        data = load(workspace)
    except tomllib.TOMLDecodeError as exc:
        return [f"`{MANIFEST}` is not valid TOML: {exc}"]
    if data is None:
        return [(f"`{MANIFEST}` is missing: record where each baseline comes from (official "
                "repository + commit, library + version, or a reimplementation with its "
                "reason and parity check), or `none = \"<why>\"` (see the engineer guide)")]
    entries = data.get("baseline", [])
    if not entries:
        none = data.get("none")
        return [] if isinstance(none, str) and none.strip() else [
            f"`{MANIFEST}` lists no [[baseline]] and gives no `none` reason"]
    found = []
    for i, b in enumerate(entries):
        name = b.get("name") or f"baseline #{i + 1}"
        source = b.get("source")
        if source not in SOURCES:
            found.append(f"{name}: `source` must be one of {', '.join(SOURCES)}")
            continue
        missing = [k for k in REQUIRED[source] if not str(b.get(k, "")).strip()]
        if missing:
            found.append(f"{name}: {source} baseline lacks {', '.join(missing)}")
            continue
        if source == "official":
            if not re.match(r"https?://", b["repo"]):
                found.append(f"{name}: `repo` must be a URL")
            if not _COMMIT.fullmatch(b["commit"].lower()):
                found.append(f"{name}: `commit` must be the full 40-character hash")
        elif source == "library" and not _EXACT_VERSION.fullmatch(b["version"]):
            found.append(f"{name}: `version` must be one exact version, not a range")
        elif source == "reimplementation":
            parity = workspace / b["parity"]
            if not parity.is_file() or not parity.read_text(encoding="utf-8",
                                                            errors="replace").strip():
                found.append(f"{name}: parity evidence `{b['parity']}` is missing or empty")
    return found


async def _get(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
    from tar_lab.integrations.undermind.http import make_http_client

    async with make_http_client(url, timeout=httpx2.Timeout(30),
                                follow_redirects=True) as client:
        resp = await client.get(url, headers=dict(headers))
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


async def _ls_remote(url: str) -> bool | None:
    """Does the repository exist (``git ls-remote``, no API quota)? ``None``: unknown."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "ls-remote", "--exit-code", url, "HEAD", env=env,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await asyncio.wait_for(proc.wait(), 30) == 0
    except (OSError, TimeoutError):
        return None


def _license_ok(declared: str, found: str | None) -> bool:
    if not found:
        return True
    a, b = (re.sub(r"[^a-z0-9]", "", s.lower()) for s in (declared, found))
    return a in b or b in a


async def online(workspace: Path, fetch: Fetch = _get,
                 ls_remote: Callable[[str], Awaitable[bool | None]] = _ls_remote
                 ) -> list[str]:
    """Check each official repository, commit and licence on GitHub and each library
    release on PyPI. Returns findings; network failures are reported, not hidden."""
    try:
        data = load(workspace) or {}
    except tomllib.TOMLDecodeError:
        return []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "TAR-Lab"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    found = []
    for b in data.get("baseline", []):
        name = b.get("name", "?")
        try:
            if b.get("source") in ("official", "reimplementation") and b.get(
                    "repo", b.get("follows")):
                url = str(b.get("repo") or b.get("follows"))
                m = _GITHUB.match(url)
                if not m:
                    if b.get("source") == "official":
                        found.append(f"{name}: {url} is not on GitHub; not checked online")
                    continue
                api = f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}"
                status, repo = await fetch(api, headers)
                if status in (403, 429):
                    exists = await ls_remote(url)
                    found.append(f"{name}: GitHub API rate limit reached (set GITHUB_TOKEN); "
                                 + ("repository exists, commit and licence not checked"
                                    if exists else f"repository {url} not found"
                                    if exists is False else "nothing checked"))
                    continue
                if status != 200:
                    found.append(f"{name}: GitHub repository {url} not found (HTTP {status})")
                    continue
                if repo.get("archived"):
                    found.append(f"{name}: {url} is archived (fine if pinned; note it)")
                spdx = (repo.get("license") or {}).get("spdx_id")
                if b.get("license") and not _license_ok(b["license"], spdx):
                    found.append(f"{name}: licence declared {b['license']!r}, GitHub says "
                                 f"{spdx!r}")
                if spdx in (None, "NOASSERTION") and b.get("source") == "official":
                    found.append(f"{name}: GitHub shows no licence for {url}; reuse may not "
                                 "be permitted")
                if b.get("commit"):
                    status, _ = await fetch(f"{api}/commits/{b['commit']}", headers)
                    if status != 200:
                        found.append(f"{name}: commit {b['commit'][:12]} not in {url} "
                                     f"(HTTP {status})")
            elif b.get("source") == "library":
                status, info = await fetch(
                    f"https://pypi.org/pypi/{b['package']}/{b['version']}/json", {})
                if status != 200:
                    found.append(f"{name}: {b['package']}=={b['version']} is not on PyPI "
                                 f"(HTTP {status})")
                    continue
                meta = info.get("info") or {}
                lic = meta.get("license_expression") or meta.get("license")
                if b.get("license") and lic and len(lic) < 100 and \
                        not _license_ok(b["license"], lic):
                    found.append(f"{name}: licence declared {b['license']!r}, PyPI says "
                                 f"{lic!r}")
        except (httpx2.HTTPError, OSError, ValueError, KeyError, TypeError,
                AttributeError) as exc:
            found.append(f"{name}: online check failed ({type(exc).__name__}: {exc})")
    return found


def check(workspace: Path, with_online: bool = False) -> tuple[list[str], list[str]]:
    """Local problems (block sealing) and online findings."""
    local = problems(workspace)
    remote = asyncio.run(online(workspace)) if with_online else []
    return local, remote

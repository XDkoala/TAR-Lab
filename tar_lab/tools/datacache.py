"""Download public datasets once and keep them, with provenance, in the user cache.

Each file lives in ``~/.cache/tar-lab/data/<name>`` next to ``<name>.meta.json`` (source
URL, SHA-256, download time). A copy younger than ``max_age_days`` is used as is; an older
one is refreshed, and if every source fails the old copy is still used and marked stale.
Only public data goes here, never credentials.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx2

Fetch = Callable[[str], bytes]


class DataUnavailable(RuntimeError):
    """No copy on disk and every source failed."""


@dataclass(frozen=True)
class Cached:
    path: Path
    url: str
    sha256: str
    fetched_at: float
    stale: bool = False  # refresh failed; an older copy is used
    error: str = ""

    def provenance(self) -> dict[str, object]:
        d = asdict(self)
        d["path"] = str(self.path)
        d["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.fetched_at))
        return d


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "tar-lab" / "data"


async def _aget(url: str) -> bytes:
    from tar_lab.integrations.undermind.http import make_http_client

    async with make_http_client(url, timeout=httpx2.Timeout(120, connect=30),
                                follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "TAR-Lab (research platform)"})
    if resp.status_code != 200:
        raise OSError(f"HTTP {resp.status_code}")
    return resp.content


def http_get(url: str) -> bytes:
    """Blocking GET; safe to call while an event loop runs (it uses its own thread)."""
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, _aget(url)).result()


def fetch(name: str, urls: Sequence[str], *, max_age_days: float = 1.0,
          get: Fetch = http_get, validate: Callable[[bytes], None] | None = None,
          offline: bool = False, root: Path | None = None) -> Cached:
    """The cached file ``name``, refreshed from the first working URL when too old.

    ``validate`` raises ``ValueError`` on a response that is not the expected data (an
    error page, a Git LFS pointer); the next URL is tried."""
    root = root or cache_dir()
    path, meta_path = root / name, root / f"{name}.meta.json"
    meta = None
    if path.is_file() and meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            meta = None
    if meta and (offline or time.time() - meta["fetched_at"] < max_age_days * 86400):
        return Cached(path, meta["url"], meta["sha256"], meta["fetched_at"])
    errors = []
    if not offline:
        for url in urls:
            try:
                data = get(url)
                if validate:
                    validate(data)
            except (OSError, ValueError, httpx2.HTTPError,
                    concurrent.futures.TimeoutError) as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}"[:300])
                continue
            root.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)
            new = Cached(path, url, hashlib.sha256(data).hexdigest(), time.time())
            meta_path.write_text(json.dumps({"url": new.url, "sha256": new.sha256,
                                             "fetched_at": new.fetched_at}), encoding="utf-8")
            return new
    error = "; ".join(errors) or "offline"
    if meta:
        return Cached(path, meta["url"], meta["sha256"], meta["fetched_at"], stale=True,
                      error=error)
    raise DataUnavailable(f"{name}: no cached copy and no source worked ({error})")

from __future__ import annotations

from pathlib import Path

import pytest

from tar_lab.tools.datacache import DataUnavailable, fetch


def test_fetch_caches_refreshes_and_falls_back(tmp_path: Path) -> None:
    calls: list[str] = []

    def get(url: str) -> bytes:
        calls.append(url)
        if "bad" in url:
            raise OSError("HTTP 503")
        return b"[1]"

    first = fetch("x.json", ["https://bad", "https://good"], get=get, root=tmp_path)
    assert first.url == "https://good" and not first.stale and first.path.read_bytes() == b"[1]"
    again = fetch("x.json", ["https://good"], get=get, root=tmp_path)
    assert again.sha256 == first.sha256 and calls == ["https://bad", "https://good"]
    stale = fetch("x.json", ["https://bad"], get=get, root=tmp_path, max_age_days=0)
    assert stale.stale and "HTTP 503" in stale.error

    def not_json(data: bytes) -> None:
        raise ValueError("pointer")

    with pytest.raises(DataUnavailable, match="pointer"):
        fetch("y.json", ["https://good"], get=get, root=tmp_path, validate=not_json)
    with pytest.raises(DataUnavailable, match="offline"):
        fetch("z.json", ["https://good"], get=get, root=tmp_path, offline=True)

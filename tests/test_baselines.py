from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anyio

from tar_lab.core import baselines, seal

COMMIT = "e01491fad6434b2245a3b8ca201dd7faedcc458c"


def manifest(ws: Path, text: str) -> None:
    (ws / "eval" / "final").mkdir(parents=True, exist_ok=True)
    (ws / baselines.MANIFEST).write_text(text)


def test_manifest_is_required_and_validated(tmp_path: Path) -> None:
    assert any("baselines.toml` is missing" in p for p in baselines.problems(tmp_path))
    assert any("baselines.toml` is missing" in p for p in seal.problems(tmp_path))
    manifest(tmp_path, "")
    assert baselines.problems(tmp_path) == [
        "`eval/final/baselines.toml` lists no [[baseline]] and gives no `none` reason"]
    manifest(tmp_path, 'none = "ablations of one method"\n')
    assert baselines.problems(tmp_path) == []
    manifest(tmp_path, f"""
[[baseline]]
name = "A"
source = "official"
repo = "https://github.com/o/a"
commit = "abc123"
license = "MIT"
[[baseline]]
name = "B"
source = "library"
package = "stable-baselines3"
version = ">=2"
license = "MIT"
[[baseline]]
name = "C"
source = "reimplementation"
follows = "https://github.com/o/c"
reason = "too large"
parity = "reports/parity.md"
[[baseline]]
name = "D"
source = "from memory"
[[baseline]]
name = "E"
source = "official"
repo = "https://github.com/o/e"
commit = "{COMMIT}"
""")
    assert baselines.problems(tmp_path) == [
        "A: `commit` must be the full 40-character hash",
        "B: `version` must be one exact version, not a range",
        "C: parity evidence `reports/parity.md` is missing or empty",
        "D: `source` must be one of official, library, reimplementation",
        "E: official baseline lacks license"]


def test_online_check(tmp_path: Path) -> None:
    manifest(tmp_path, f"""
[[baseline]]
name = "A"
source = "official"
repo = "https://github.com/o/a"
commit = "{COMMIT}"
license = "Apache-2.0"
[[baseline]]
name = "B"
source = "library"
package = "nopkg"
version = "1.0"
license = "MIT"
[[baseline]]
name = "C"
source = "official"
repo = "https://github.com/o/limited"
commit = "{COMMIT}"
license = "MIT"
""")
    calls: list[str] = []

    async def fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        calls.append(url)
        if url.endswith("/repos/o/a"):
            return 200, {"license": {"spdx_id": "MIT"}}
        if "/commits/" in url:
            return 404, None
        if "limited" in url:
            return 403, None
        return 404, None

    async def ls_remote(url: str) -> bool | None:
        return True

    found = anyio.run(lambda: baselines.online(tmp_path, fetch, ls_remote))
    assert found == [
        "A: licence declared 'Apache-2.0', GitHub says 'MIT'",
        f"A: commit {COMMIT[:12]} not in https://github.com/o/a (HTTP 404)",
        "B: nopkg==1.0 is not on PyPI (HTTP 404)",
        ("C: GitHub API rate limit reached (set GITHUB_TOKEN); repository exists, commit and "
        "licence not checked")]

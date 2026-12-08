"""The built wheel carries its data: venue templates load from an installed copy."""
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

CHECK = """
import sys
from datetime import datetime, timezone
from pathlib import Path
import tar_lab
from tar_lab.agents import guides
from tar_lab.tools import venues as V
site = Path(sys.argv[1]).resolve()
assert Path(tar_lab.__file__).resolve().is_relative_to(site), tar_lab.__file__
assert (V.local_venue("ICLR 2027") or {})["pages"] == 9
now = datetime(2026, 12, 1, tzinfo=timezone.utc)
cat = V.catalog(offline=True)
assert V.intake_brief("a world-model paper at CCF A", now, cat).startswith("Venue facts")
assert str(site / "tar_lab" / "templates" / "venues" / "iclr") in V.facts("ICLR 2027", now, cat)["lines"][1]
assert (guides.VENUE_TEMPLATES / "iclr").is_dir()
assert str(guides.ENGINE_EXAMPLE) not in guides.GUIDES["engineer"]
from tar_lab.evals import trust
assert Path(trust.__file__).resolve().is_relative_to(site) and len(trust.load("rigor")) == 49
print("ok")
"""


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")
def test_installed_wheel_has_its_data(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    # sdist first, then the wheel from it: both must carry the data.
    subprocess.run(["uv", "build", "--out-dir", str(tmp_path / "dist")], cwd=ROOT, env=env,
                   check=True, capture_output=True)
    site = tmp_path / "site"
    with zipfile.ZipFile(next((tmp_path / "dist").glob("*.whl"))) as wheel:
        wheel.extractall(site)
    env |= {"XDG_CACHE_HOME": str(tmp_path / "cache"), "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_STATE_HOME": str(tmp_path / "state"), "HOME": str(tmp_path / "home")}
    run = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(site)!r})\n"
                          + CHECK, str(site)], check=False, cwd=tmp_path, env=env,
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "ok"

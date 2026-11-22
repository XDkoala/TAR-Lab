import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from tar_lab.figures import build as fb

PY = fb.figures_python()
pytestmark = pytest.mark.skipif(PY is None, reason="needs the figures environment")


def in_env(code: str, cwd: Path) -> str:
    """Run ``code`` in the figures environment with ``tarlab_stats`` importable."""
    assert PY is not None
    proc = subprocess.run([str(PY), "-c", f"import sys; sys.path.insert(0, {str(fb.STATS.parent)!r})\n"
                           + textwrap.dedent(code)], cwd=cwd, capture_output=True, text=True,
                          check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def write_results(ws: Path, nan: bool = False) -> None:
    rows = []
    for arm, base in (("base", 0.5), ("ours", 0.8), ("abl", 0.52)):
        for seed in range(3):
            for ep in range(2):  # two episodes per seed: averaged before testing
                value = base + 0.01 * seed + (0.02 if ep else 0.0)
                rows.append({"arm": arm, "seed": seed, "env": "A",
                             "m": {"succ": float("nan") if nan and arm == "abl" and ep else
                                   value}})
    (ws / "results").mkdir(exist_ok=True)
    (ws / "results" / "all.json").write_text(json.dumps({"records": rows}))


def test_analyze_uses_seeds_as_units_and_corrects(tmp_path: Path) -> None:
    write_results(tmp_path)
    out = json.loads(in_env("""
        import json, tarlab_stats as ts
        from statsmodels.stats.multitest import multipletests
        r = ts.analyze({"id": "m", "inputs": ["results/*.json"], "metric": "m.succ",
                        "baseline": "base"})
        raw = [c["p"] for c in r["comparisons"]]
        r["expected"] = list(multipletests(raw, method="holm")[1])
        print(json.dumps(ts._clean(r)))
    """, tmp_path))
    base = out["summary"]["base"]
    assert base["n_seeds"] == 3 and base["ci_method"] == "student-t"
    assert base["value"] == pytest.approx(0.52)  # mean of per-seed means 0.51, 0.52, 0.53
    assert [c["p_adjusted"] for c in out["comparisons"]] == pytest.approx(out["expected"])
    ours = next(c for c in out["comparisons"] if c["arm"] == "ours")
    assert ours["diff"] == pytest.approx(0.3) and ours["direction"] == "better"
    assert out["inputs"] == {"results/all.json": out["inputs"]["results/all.json"]}
    assert set(out["versions"]) == {"numpy", "scipy", "statsmodels"}


def test_bad_data_is_refused_not_skipped(tmp_path: Path) -> None:
    write_results(tmp_path, nan=True)
    out = in_env("""
        import tarlab_stats as ts
        spec = {"id": "m", "inputs": ["results/all.json"], "metric": "m.succ",
                "baseline": "base"}
        drop = {"nan": "drop"}
        for extra in ({}, {"min_seeds": 5, **drop}, {"metric": "m.nope"},
                      {"arms": ["ghost"], **drop}):
            try:
                ts.analyze({**spec, **extra})
                print("ok")
            except ts.StatsError as exc:
                print("refused:", exc)
        r = ts.analyze({**spec, "nan": "drop"})
        print(r["dropped_rows"], r["warnings"][-1])
    """, tmp_path).splitlines()
    assert "is not finite" in out[0] and "fewer than 5 seeds" in out[1]
    assert "no field 'm.nope'" in out[2] and "['ghost'] not in the data" in out[3]
    assert out[4].startswith("3 3 non-finite row(s) dropped")


def test_iqm_over_tasks_uses_a_stratified_bootstrap(tmp_path: Path) -> None:
    write_results(tmp_path)
    out = json.loads(in_env("""
        import json, tarlab_stats as ts
        r = ts.analyze({"id": "m", "inputs": ["results/all.json"], "metric": "m.succ",
                        "task": "env", "aggregate": "iqm", "baseline": "base",
                        "test": "paired_t"})
        print(json.dumps(ts._clean(r["summary"]["ours"])))
    """, tmp_path))
    assert out["ci_method"] == "percentile bootstrap"
    assert out["ci"][0] <= out["value"] <= out["ci"][1]


def test_stats_run_writes_results(tmp_path: Path) -> None:
    write_results(tmp_path)
    (tmp_path / "analysis").mkdir()
    (tmp_path / "analysis" / "stats.toml").write_text(
        '[[comparison]]\nid = "main"\ninputs = ["results/all.json"]\nmetric = "m.succ"\n'
        'baseline = "base"\ntest = "permutation"\n')
    assert fb.run_stats(tmp_path) == 0
    result = json.loads((tmp_path / "results" / "stats" / "main.json").read_text())
    assert result["test"] == "permutation" and len(result["comparisons"]) == 2
    (tmp_path / "analysis" / "stats.toml").write_text(
        '[[comparison]]\nid = "main"\ninputs = ["results/none.json"]\nmetric = "m"\n'
        'baseline = "base"\n')
    assert fb.run_stats(tmp_path) == 1

"""Statistics over experiment results, with established libraries (``tarlab stats run``).

Runs in the figures environment (numpy, scipy, statsmodels). Analysis code should not
hand-write tests, intervals or multiple-comparison corrections: declare the comparisons in
``analysis/stats.toml`` and run ``tarlab stats run``, or ``import tarlab_stats as ts`` in a
figure or table script and call ``ts.analyze({...})`` with the same keys::

    [[comparison]]
    id = "main"
    inputs = ["results/final/o12/*/metrics.json"]   # JSON (record, list, or {"records": [...]}),
                                                    # JSONL or CSV; globs allowed
    metric = "success_rate"                         # dotted path into each record
    arm = "arm"                                     # field naming the method (default "arm")
    seed = "seed"                                   # field naming the seed (default "seed")
    task = "env"                                    # optional: environment / dataset field
    where = { split = "test" }                      # optional: keep matching records only
    baseline = "baseline"
    arms = ["ours", "ablation"]                     # default: every other arm
    aggregate = "mean"                              # mean | iqm (interquartile mean)
    test = "welch"                                  # welch | mannwhitney | permutation |
                                                    # paired_t | wilcoxon (paired by seed)
    correction = "holm"                             # holm | bonferroni | fdr_bh | none
    level = 0.95                                    # confidence level of the intervals
    alpha = 0.05
    higher_is_better = true
    min_seeds = 2
    nan = "error"                                   # error | drop (dropped rows are reported)
    out = "results/stats/main.json"                 # default: results/stats/<id>.json

The seed is the statistical unit: rows sharing (arm, task, seed), such as episodes, are
averaged first. Over several tasks every seed is reduced to its mean over tasks for the
tests, and intervals use a stratified bootstrap (seeds resampled within each task), as
recommended for few-seed evaluations (Agarwal et al., "Deep RL at the Edge of the
Statistical Precipice", NeurIPS 2021). A missing field, a non-numeric or non-finite value,
or too few seeds is an error, never silently skipped.
"""

from __future__ import annotations

import csv
import glob
import hashlib
import json
import math
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

TESTS = ("welch", "mannwhitney", "permutation", "paired_t", "wilcoxon")
PAIRED = ("paired_t", "wilcoxon")
CORRECTIONS = ("holm", "bonferroni", "fdr_bh", "none")
AGGREGATES = ("mean", "iqm")
SPEC = "analysis/stats.toml"
OUT_DIR = "results/stats"
N_BOOT = 10000
DEFAULTS: dict[str, Any] = {
    "arm": "arm", "seed": "seed", "task": None, "where": {}, "arms": None,
    "aggregate": "mean", "test": "welch", "correction": "holm", "level": 0.95, "alpha": 0.05,
    "higher_is_better": True, "min_seeds": 2, "nan": "error", "out": None}


class StatsError(ValueError):
    pass


# --- loading ---------------------------------------------------------------------------


def expand(patterns: Sequence[str], root: Path) -> list[Path]:
    files: list[Path] = []
    for pattern in patterns:
        hits = sorted(glob.glob(str(root / pattern), recursive=True))
        if not hits:
            raise StatsError(f"input {pattern!r} matches no file")
        files += [Path(h) for h in hits if Path(h).is_file()]
    return files


def load_records(files: Sequence[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        if f.suffix == ".csv":
            records += [dict(r, _file=str(f)) for r in csv.DictReader(text.splitlines())]
            continue
        if f.suffix == ".jsonl":
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            data = json.loads(text)
            items = data.get("records", [data]) if isinstance(data, dict) else data
        for item in items:
            if not isinstance(item, dict):
                raise StatsError(f"{f}: records must be JSON objects")
            records.append(dict(item, _file=str(f)))
    return records


def field(record: Mapping[str, Any], dotted: str) -> Any:
    value: Any = record
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            raise StatsError(f"{record.get('_file', 'record')}: no field {dotted!r}")
        value = value[part]
    return value


def per_seed(records: Sequence[Mapping[str, Any]], metric: str, *, arm: str = "arm",
             seed: str = "seed", task: str | None = None,
             where: Mapping[str, Any] | None = None, nan: str = "error"
             ) -> tuple[dict[str, dict[str, dict[str, float]]], int]:
    """``{arm: {task: {seed: mean metric}}}`` and the number of rows dropped as non-finite."""
    sums: dict[tuple[str, str, str], list[float]] = {}
    dropped = 0
    for r in records:
        if any(str(field(r, k)) != str(v) for k, v in (where or {}).items()):
            continue
        raw = field(r, metric)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise StatsError(f"{r.get('_file', 'record')}: {metric}={raw!r} is not a number") from None
        if not math.isfinite(value):
            if nan != "drop":
                raise StatsError(f"{r.get('_file', 'record')}: {metric}={raw!r} is not "
                                 f"finite (set nan = \"drop\" to drop and report such rows)")
            dropped += 1
            continue
        key = (str(field(r, arm)), str(field(r, task)) if task else "-", str(field(r, seed)))
        sums.setdefault(key, []).append(value)
    out: dict[str, dict[str, dict[str, float]]] = {}
    for (a, t, s), values in sorted(sums.items()):
        out.setdefault(a, {}).setdefault(t, {})[s] = sum(values) / len(values)
    return out, dropped


# --- statistics ------------------------------------------------------------------------


def _aggregate(name: str) -> Any:
    import numpy as np
    from scipy import stats

    if name == "iqm":
        return lambda x, axis=-1: stats.trim_mean(x, 0.25, axis=axis)
    return lambda x, axis=-1: np.mean(x, axis=axis)


def summarize(by_task: Mapping[str, Mapping[str, float]], aggregate: str = "mean",
              level: float = 0.95) -> dict[str, Any]:
    """Point estimate and confidence interval over seeds (stratified by task)."""
    import numpy as np
    from scipy import stats

    samples = [np.array(list(seeds.values())) for seeds in by_task.values()]
    pooled = np.concatenate(samples)
    agg = _aggregate(aggregate)
    value = float(agg(pooled))
    if aggregate == "mean" and len(samples) == 1:
        x = samples[0]
        sem = float(np.std(x, ddof=1) / math.sqrt(len(x)))
        half = float(stats.t.ppf(0.5 + level / 2, len(x) - 1)) * sem
        ci, method = [value - half, value + half], "student-t"
    else:
        def statistic(*xs: Any, axis: int = -1) -> Any:
            return agg(np.concatenate(xs, axis=axis), axis=axis)

        res = stats.bootstrap(samples, statistic, n_resamples=N_BOOT, confidence_level=level,
                              method="percentile", rng=np.random.default_rng(0))
        ci = [float(res.confidence_interval.low), float(res.confidence_interval.high)]
        method = "stratified percentile bootstrap" if len(samples) > 1 else \
            "percentile bootstrap"
    return {"value": value, "ci": ci, "ci_method": method, "std": float(np.std(pooled, ddof=1)),
            "n_seeds": min(len(s) for s in samples), "n_tasks": len(samples),
            "seeds": sorted({s for seeds in by_task.values() for s in seeds})}


def seed_means(by_task: Mapping[str, Mapping[str, float]]) -> dict[str, float]:
    """Each seed's mean over tasks; every seed must cover every task."""
    seeds = set.intersection(*(set(s) for s in by_task.values()))
    every = set.union(*(set(s) for s in by_task.values()))
    if seeds != every:
        raise StatsError(f"seeds {sorted(every - seeds)} miss some tasks")
    return {s: sum(t[s] for t in by_task.values()) / len(by_task) for s in sorted(seeds)}


def compare(base: Mapping[str, float], other: Mapping[str, float], test: str = "welch",
            level: float = 0.95) -> dict[str, Any]:
    """Two-sided test of ``other`` against ``base`` (per-seed values); difference = other -
    base, with its confidence interval and a standardized effect size."""
    import numpy as np
    from scipy import stats

    if test in PAIRED:
        common = sorted(set(base) & set(other))
        if set(base) != set(other):
            raise StatsError(f"{test} pairs by seed, but the seeds differ: "
                             f"{sorted(set(base) ^ set(other))}")
        x, y = np.array([base[s] for s in common]), np.array([other[s] for s in common])
        d = y - x
        sd = float(np.std(d, ddof=1))
        effect = float(np.mean(d) / sd) if sd > 0 else math.nan
        if test == "paired_t":
            res = stats.ttest_rel(y, x)
            lo, hi = res.confidence_interval(level)
            p, ci = float(res.pvalue), [float(lo), float(hi)]
        else:
            p = float(stats.wilcoxon(y, x).pvalue)
            ci = _boot_diff([d], level)
        return {"test": test, "diff": float(np.mean(d)), "diff_ci": ci, "p": p,
                "effect_size": effect, "effect_size_name": "d_z", "n": [len(x), len(y)]}
    x, y = np.array(list(base.values())), np.array(list(other.values()))
    pooled = math.sqrt(((len(x) - 1) * np.var(x, ddof=1) + (len(y) - 1) * np.var(y, ddof=1))
                       / (len(x) + len(y) - 2))
    effect = float((np.mean(y) - np.mean(x)) / pooled) if pooled > 0 else math.nan
    res = stats.ttest_ind(y, x, equal_var=False)
    lo, hi = res.confidence_interval(level)
    ci = [float(lo), float(hi)]
    if test == "welch":
        p = float(res.pvalue)
    elif test == "mannwhitney":
        p = float(stats.mannwhitneyu(y, x, alternative="two-sided").pvalue)
    elif test == "permutation":
        p = float(stats.permutation_test(
            (y, x), lambda a, b, axis=-1: np.mean(a, axis=axis) - np.mean(b, axis=axis),
            n_resamples=N_BOOT, vectorized=True, rng=np.random.default_rng(0)).pvalue)
    else:
        raise StatsError(f"unknown test {test!r}; use one of {', '.join(TESTS)}")
    return {"test": test, "diff": float(np.mean(y) - np.mean(x)), "diff_ci": ci, "p": p,
            "effect_size": effect, "effect_size_name": "cohen_d", "n": [len(x), len(y)]}


def _boot_diff(samples: list[Any], level: float) -> list[float]:
    import numpy as np
    from scipy import stats

    res = stats.bootstrap(samples, np.mean, n_resamples=N_BOOT, confidence_level=level,
                          method="percentile", rng=np.random.default_rng(0))
    return [float(res.confidence_interval.low), float(res.confidence_interval.high)]


def correct(pvalues: Sequence[float], method: str = "holm", alpha: float = 0.05
            ) -> tuple[list[float], list[bool]]:
    """Adjusted p-values and rejections (statsmodels ``multipletests``)."""
    if method == "none" or not pvalues:
        return list(pvalues), [p < alpha for p in pvalues]
    if method not in CORRECTIONS:
        raise StatsError(f"unknown correction {method!r}; use one of {', '.join(CORRECTIONS)}")
    from statsmodels.stats.multitest import multipletests

    reject, adjusted, _, _ = multipletests(list(pvalues), alpha=alpha, method=method)
    return [float(p) for p in adjusted], [bool(r) for r in reject]


# --- one declared comparison -----------------------------------------------------------


def _check(spec: Mapping[str, Any]) -> dict[str, Any]:
    missing = [k for k in ("id", "inputs", "metric", "baseline") if k not in spec]
    if missing:
        raise StatsError(f"comparison {spec.get('id', '?')!r} lacks {', '.join(missing)}")
    unknown = set(spec) - set(DEFAULTS) - {"id", "inputs", "metric", "baseline"}
    if unknown:
        raise StatsError(f"comparison {spec['id']!r}: unknown keys {sorted(unknown)}")
    full = {**DEFAULTS, **spec}
    for key, allowed in (("test", TESTS), ("correction", CORRECTIONS),
                         ("aggregate", AGGREGATES), ("nan", ("error", "drop"))):
        if full[key] not in allowed:
            raise StatsError(f"comparison {spec['id']!r}: {key} must be one of "
                             f"{', '.join(allowed)}")
    if isinstance(full["inputs"], str):
        full["inputs"] = [full["inputs"]]
    return full


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def analyze(spec: Mapping[str, Any], root: Path | str = ".") -> dict[str, Any]:
    """Run one comparison spec (the keys of a ``[[comparison]]`` table)."""
    import numpy as np
    import scipy
    import statsmodels

    s = _check(spec)
    root = Path(root)
    files = expand(s["inputs"], root)
    data, dropped = per_seed(load_records(files), s["metric"], arm=s["arm"], seed=s["seed"],
                             task=s["task"], where=s["where"], nan=s["nan"])
    if s["baseline"] not in data:
        raise StatsError(f"baseline {s['baseline']!r} not in the data (arms: {sorted(data)})")
    arms = s["arms"] or [a for a in data if a != s["baseline"]]
    absent = [a for a in arms if a not in data]
    if absent:
        raise StatsError(f"arms {absent} not in the data (arms: {sorted(data)})")
    tasks = set(data[s["baseline"]])
    warnings: list[str] = []
    summary: dict[str, Any] = {}
    for a in [s["baseline"], *arms]:
        if set(data[a]) != tasks:
            raise StatsError(f"arm {a!r} covers tasks {sorted(data[a])}, baseline covers "
                             f"{sorted(tasks)}")
        few = {t: len(seeds) for t, seeds in data[a].items() if len(seeds) < s["min_seeds"]}
        if few:
            raise StatsError(f"arm {a!r} has fewer than {s['min_seeds']} seeds: {few}")
        summary[a] = summarize(data[a], s["aggregate"], s["level"])
    base = seed_means(data[s["baseline"]])
    results = [dict(arm=a, **compare(base, seed_means(data[a]), s["test"], s["level"]))
               for a in arms]
    adjusted, reject = correct([r["p"] for r in results], s["correction"], s["alpha"])
    sign = 1 if s["higher_is_better"] else -1
    for r, p_adj, rej in zip(results, adjusted, reject, strict=True):
        r.update(p_adjusted=p_adj, significant=rej,
                 direction="better" if sign * r["diff"] > 0 else
                 "worse" if sign * r["diff"] < 0 else "equal")
        if s["test"] in ("mannwhitney", "wilcoxon", "permutation") and min(r["n"]) < 6:
            warnings.append(f"{r['arm']}: a {s['test']} test with {min(r['n'])} seeds per arm "
                            "cannot reach small p-values; report the interval")
    if dropped:
        warnings.append(f"{dropped} non-finite row(s) dropped (nan = \"drop\")")
    return {"id": s["id"], "metric": s["metric"], "baseline": s["baseline"],
            "aggregate": s["aggregate"], "test": s["test"], "correction": s["correction"],
            "level": s["level"], "alpha": s["alpha"],
            "higher_is_better": s["higher_is_better"], "summary": summary,
            "comparisons": results, "dropped_rows": dropped, "warnings": warnings,
            "spec": {k: v for k, v in s.items() if v is not None},
            "inputs": {os.path.relpath(f, root): _sha256(f) for f in files},
            "versions": {"numpy": np.__version__, "scipy": scipy.__version__,
                         "statsmodels": statsmodels.__version__}}


def _clean(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def render(result: Mapping[str, Any]) -> str:
    lines = [(f"{result['id']}: {result['metric']} ({result['aggregate']}, "
             f"{result['level']:.0%} CI), {result['test']} test, {result['correction']} "
             "correction")]
    for arm, s in result["summary"].items():
        lines.append(f"  {arm:<20} {s['value']:.4g} [{s['ci'][0]:.4g}, {s['ci'][1]:.4g}]  "
                     f"n={s['n_seeds']} seeds x {s['n_tasks']} task(s)")
    for c in result["comparisons"]:
        lines.append(f"  {c['arm']} - {result['baseline']}: {c['diff']:+.4g} "
                     f"[{c['diff_ci'][0]:.4g}, {c['diff_ci'][1]:.4g}]  p={c['p']:.3g}  "
                     f"p_adj={c['p_adjusted']:.3g}  {'significant' if c['significant'] else 'n.s.'}")
    lines += [f"  warning: {w}" for w in result["warnings"]]
    return "\n".join(lines)


def run(spec_path: Path, root: Path, only: Sequence[str] | None = None) -> int:
    try:
        specs = tomllib.loads(spec_path.read_text(encoding="utf-8")).get("comparison", [])
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"cannot read {spec_path}: {exc}", file=sys.stderr)
        return 2
    if not specs:
        print(f"{spec_path} declares no [[comparison]]", file=sys.stderr)
        return 2
    ok = True
    for spec in specs:
        if only and spec.get("id") not in only:
            continue
        try:
            result = analyze(spec, root)
        except (StatsError, OSError, json.JSONDecodeError) as exc:
            print(f"{spec.get('id', '?')}: FAILED: {exc}")
            ok = False
            continue
        out = root / (spec.get("out") or f"{OUT_DIR}/{spec['id']}.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(_clean(result), indent=2) + "\n", encoding="utf-8")
        print(render(result) + f"\n  -> {os.path.relpath(out, root)}")
    return 0 if ok else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    only = [a.split("=", 1)[1] for a in args if a.startswith("--only=")]
    paths = [a for a in args if not a.startswith("--")]
    sys.exit(run(Path(paths[0] if paths else SPEC), Path.cwd(), only or None))

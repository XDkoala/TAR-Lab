"""Which executors exist and which one runs what (tiers, main agent, dispatcher, fallbacks).

Executors whose tool is missing (no Codex or Devin CLI, an API profile without a key) are
still listed but report why in ``unavailable()``; roles and agents assigned to them move to
an available one with a warning, so a machine with only an API model works out of the box.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from tar_lab.core.workorder import Executor

if TYPE_CHECKING:
    from tar_lab.integrations.ai_scientist import AIScientistEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TIERS = {"high": "devin", "medium": "codex", "low": "codex"}
# Substitutes, in order, when the configured executor is unavailable.
PREFER_STRONG = ("devin", "codex", "api")
PREFER_ROUTINE = ("codex", "devin", "api")


def engine(name: str, *, pipeline: bool = False) -> AIScientistEngine:
    """The engines run natively: agents launch through a locally built headless CLI
    (``.tools/headless``) and find ``codex`` on ``PATH``."""
    from tar_lab.integrations.ai_scientist import AIScientistEngine
    from tar_lab.integrations.cli_agents.codex import find_codex

    workspace = REPO_ROOT.parent
    runs = Path(os.environ.get("TARLAB_RUNS_DIR") or workspace / "runs")
    headless = workspace / ".tools" / "headless" / "dist" / "cli.js"
    try:
        tools = {"codex": Path(find_codex())}
    except FileNotFoundError:
        tools = {}
    return AIScientistEngine(REPO_ROOT / "engines" / name, runs, workspace / ".tools" / "node",
                             headless if headless.is_file() else None, tools, pipeline)


def build() -> dict[str, Executor]:
    """Every known executor: the CLI agents, the engines and one per API profile."""
    from tar_lab.integrations.ai_scientist import AIScientistExecutor
    from tar_lab.integrations.api import executors as api_executors
    from tar_lab.integrations.cli_agents.codex import CodexExecutor
    from tar_lab.integrations.cli_agents.devin import DevinExecutor

    codex = CodexExecutor()
    found: dict[str, Executor] = {
        "codex": codex,
        "devin": DevinExecutor(),
        "ai-scientist": AIScientistExecutor(engine("ai-scientist-v3"), model=codex.model),
        "ai-scientist-original": AIScientistExecutor(
            engine("ai-scientist-v3-original", pipeline=True), name="ai-scientist-original",
            model=codex.model),
    }
    try:
        found.update(api_executors())
    except RuntimeError as exc:  # a broken models.toml must not take the CLI agents down
        print(f"Warning: {exc}", file=sys.stderr)
    return found


def unavailable(executor: object) -> str | None:
    """Why ``executor`` cannot run on this machine now, or None."""
    check = getattr(executor, "unavailable", None)
    return check() if callable(check) else None


def _substitute(want: str, executors: Mapping[str, object], prefer: tuple[str, ...],
                what: str, *, needs_ask: bool = False) -> str:
    problem = unavailable(executors.get(want))
    if problem is None:
        return want
    for name in prefer:
        candidate = executors.get(name)
        if name == want or candidate is None or unavailable(candidate) is not None:
            continue
        if needs_ask and not callable(getattr(candidate, "ask", None)):
            continue
        print(f"Warning: {want} is unavailable ({problem}); {what} runs on {name}.",
              file=sys.stderr)
        return name
    return want  # nothing better: keep it, the preflight check reports what is missing


def fallbacks() -> dict[str, str]:
    """``TARLAB_FALLBACK=codex=devin,devin=codex``: executor to use when one is out of quota.
    Default ``devin=codex``: Devin's weekly quota is the scarce one and Codex bills nothing
    extra; ``codex=devin`` stays off because Devin charges extra usage beyond its plan. Set
    ``TARLAB_FALLBACK=none`` to wait for quotas to reset instead."""
    raw = os.environ.get("TARLAB_FALLBACK", "devin=codex")
    pairs = (item.split("=", 1) for item in raw.split(","))
    return {a.strip(): b.strip() for a, *rest in pairs for b in rest if a.strip() and b.strip()}


def tiers(executors: Mapping[str, object]) -> dict[str, str]:
    """Executor per difficulty tier: high-tier roles (designer, reviewer) on Devin, the rest
    on Codex. ``TARLAB_TIERS=high=api:strong,low=api:cheap`` overrides; an unavailable
    executor is replaced by an available one with a warning."""
    chosen = dict(DEFAULT_TIERS)
    for item in os.environ.get("TARLAB_TIERS", "").split(","):
        tier, _, name = item.partition("=")
        if tier.strip() in chosen and name.strip():
            chosen[tier.strip()] = name.strip()
    for tier, name in chosen.items():
        if name not in executors:
            raise SystemExit(f"TARLAB_TIERS: unknown executor {name!r} for tier {tier}")
    return {tier: _substitute(name, executors,
                              PREFER_STRONG if tier == "high" else PREFER_ROUTINE,
                              f"the {tier} tier")
            for tier, name in chosen.items()}


def main_executor(executors: Mapping[str, object]) -> str:
    """The main agent talks with the user (intake questions, charter, approvals, replies), so
    it runs on Devin by default. ``TARLAB_MAIN=codex`` or ``TARLAB_MAIN=api`` overrides."""
    name = os.environ.get("TARLAB_MAIN", "").strip() or "devin"
    if not callable(getattr(executors.get(name), "ask", None)):
        raise SystemExit(f"TARLAB_MAIN: {name!r} cannot run the main agent "
                         "(use devin, codex or an api profile)")
    return _substitute(name, executors, PREFER_STRONG, "the main agent", needs_ask=True)


def dispatcher_executor(executors: Mapping[str, object], main: str) -> str | None:
    """Routine wake-ups (routine orders finished cleanly) go to a cheaper second main agent,
    Codex by default. ``TARLAB_DISPATCHER=none`` sends everything to the main agent; so does
    an unavailable dispatcher."""
    name = os.environ.get("TARLAB_DISPATCHER", "").strip() or "codex"
    if name == "none" or name == main or executors.get(name) is executors.get(main):
        return None
    if not callable(getattr(executors.get(name), "ask", None)):
        raise SystemExit(f"TARLAB_DISPATCHER: {name!r} cannot run the dispatcher "
                         "(use codex, devin, an api profile or none)")
    if (problem := unavailable(executors[name])) is not None:
        print(f"Warning: dispatcher {name} is unavailable ({problem}); the main agent "
              "handles every decision.", file=sys.stderr)
        return None
    return name

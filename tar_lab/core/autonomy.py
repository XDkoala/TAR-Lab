"""Approval gates: which stages of the work wait for which of the user's decisions.

Approval points are enforced here, in code, not only in the main agent's instructions: an
order of a gated stage is rejected until the user has answered the latest approval question
for every point gating it. Under the "human" autonomy level a default taken because the user
did not answer in time does not count as the user's decision.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from .charter import ApprovalPoint, Charter

Stage = Literal["survey", "topic", "design", "experiment", "analysis", "paper", "review"]
STAGES: tuple[Stage, ...] = ("survey", "topic", "design", "experiment", "analysis", "paper",
                             "review")
# ``paper_final`` gates nothing here: ending the project already needs the user's yes.
GATES: dict[ApprovalPoint, frozenset[str]] = {
    "topic": frozenset({"design", "experiment", "analysis", "paper"}),
    "experiment_plan": frozenset({"experiment", "analysis", "paper"}),
    "claims": frozenset({"paper"}),
}
# Entries whose topic is given (the paper under review), so no topic approval gates them.
TOPIC_GIVEN = frozenset({"review"})
# A novelty search only surveys (requirements §4).
SURVEY_ONLY = frozenset({"novelty"})
SURVEY_ONLY_STAGES = frozenset({"experiment", "analysis", "paper"})
DESIGN_CHECK = "design_check"
# A project from a paper reproduces it first; the user chose that paper, so reproduction does
# not wait for the topic approval, which settles the improvement direction instead.
REPRODUCTION = "reproduction"


# How far along the work a stage is; an order counts as the furthest stage any sign puts it in.
_RANK = {"survey": 0, "review": 0, "topic": 1, "design": 2, "experiment": 3, "analysis": 4,
         "paper": 5}
# The earliest stage each role's work can belong to (the designer writes the topic candidates,
# so it starts at "topic"; an engineer's only pre-experiment work is the topic's design check).
ROLE_FLOOR: dict[str, Stage] = {"researcher": "survey", "reviewer": "survey", "writer": "survey",
                                "designer": "topic", "analyst": "analysis",
                                "engineer": "experiment"}


def stage_of(order: Mapping[str, object]) -> Stage:
    """The stage an order belongs to: the furthest of its role's floor, what its kind and
    deliverables show (engine runs and final evaluations are experiments; a writer producing
    the paper is the paper stage) and what it declares. A declared stage can only move an
    order later, never earlier; only a reviewer can declare "review". An engineer whose
    deliverables are all the topic's design check (or reports) is at the topic stage."""
    role = str(order.get("role", ""))
    raw = order.get("deliverables")
    deliverables = [str(d) for d in raw] if isinstance(raw, list | tuple) else []
    signs: list[Stage] = [ROLE_FLOOR.get(role, "survey")]
    if role == "engineer" and deliverables and all(
            DESIGN_CHECK in d or d.startswith("reports/") for d in deliverables):
        signs = ["topic"]
    if order.get("kind") in ("engine", "final_eval"):
        signs.append("experiment")
    if role == "writer" and any(d.startswith("paper/") or d.endswith((".tex", ".bib"))
                                for d in deliverables):
        signs.append("paper")
    declared = str(order.get("stage", ""))
    if declared in STAGES and (declared != "review" or role == "reviewer"):
        signs.insert(0, declared)  # first among equals: a reviewer's "review"
    return max(signs, key=lambda s: _RANK[s])


def reproduces(order: Mapping[str, object]) -> bool:
    """Whether every deliverable of ``order`` is reproduction work (a path naming it)."""
    raw = order.get("deliverables")
    deliverables = [str(d) for d in raw] if isinstance(raw, list | tuple) else []
    return bool(deliverables) and all(REPRODUCTION in d for d in deliverables)


def blocking_points(stage: str, charter: Charter, order: Mapping[str, object] | None = None
                    ) -> list[ApprovalPoint]:
    """Approval points of ``charter`` that gate ``stage`` (for ``order``, if given)."""
    topic_given = charter.entry in TOPIC_GIVEN or (
        charter.entry == "paper" and order is not None and reproduces(order)
        and stage != "paper")
    return [p for p in charter.approval_points if stage in GATES.get(p, frozenset())
            and not (p == "topic" and topic_given)]


def human_decides(charter: Charter, point: str) -> bool:
    """Whether only an answer from the user (not a timeout default) settles ``point``."""
    return charter.autonomy == "human" and point in GATES

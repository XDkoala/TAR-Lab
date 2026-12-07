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


def stage_of(order: Mapping[str, object]) -> Stage:
    """The stage an order belongs to: what it declares, unless what it does says otherwise
    (engine runs, final evaluations and experiment results are experiments; a writer
    producing the paper is the paper stage). The topic's design check is not an experiment."""
    kind = order.get("kind")
    if kind in ("engine", "final_eval"):
        return "experiment"
    raw = order.get("deliverables")
    deliverables = [str(d) for d in raw] if isinstance(raw, list | tuple) else []
    role = order.get("role")
    if role == "writer" and any(d.startswith("paper/") for d in deliverables):
        return "paper"
    if role == "engineer" and any(d.startswith("results/") and DESIGN_CHECK not in d
                                  for d in deliverables):
        return "experiment"
    declared = str(order.get("stage", ""))
    return declared if declared in STAGES else "survey"


def blocking_points(stage: str, charter: Charter) -> list[ApprovalPoint]:
    """Approval points of ``charter`` that gate ``stage``."""
    return [p for p in charter.approval_points if stage in GATES.get(p, frozenset())
            and not (p == "topic" and charter.entry in TOPIC_GIVEN)]


def human_decides(charter: Charter, point: str) -> bool:
    """Whether only an answer from the user (not a timeout default) settles ``point``."""
    return charter.autonomy == "human" and point in GATES

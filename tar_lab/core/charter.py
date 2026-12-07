"""Project charter: what the user asked for and the limits they set at intake."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal, cast

ApprovalPoint = Literal["topic", "experiment_plan", "claims", "paper_final", "large_change"]
APPROVAL_POINTS: tuple[ApprovalPoint, ...] = (
    "topic", "experiment_plan", "claims", "paper_final", "large_change")
TimeoutAction = Literal["default", "suspend"]
# How much the user decides (requirements §16). Each level implies approval points the charter
# cannot drop while that level is set; further points may be added.
Autonomy = Literal["autonomous", "checkpoints", "human"]
AUTONOMY_LEVELS: tuple[Autonomy, ...] = ("autonomous", "checkpoints", "human")
AUTONOMY_POINTS: dict[Autonomy, tuple[ApprovalPoint, ...]] = {
    "autonomous": (),
    "checkpoints": ("topic",),
    "human": ("topic", "experiment_plan", "claims", "paper_final"),
}
# Where a project starts (requirements §4).
Entry = Literal["idea", "paper", "review", "novelty", "shelved"]
ENTRIES: tuple[Entry, ...] = ("idea", "paper", "review", "novelty", "shelved")


def with_required_points(points: tuple[str, ...], autonomy: Autonomy) -> tuple[ApprovalPoint, ...]:
    """``points`` plus the ones ``autonomy`` requires, known points only, in canonical order."""
    wanted = set(points) | set(AUTONOMY_POINTS[autonomy])
    return tuple(p for p in APPROVAL_POINTS if p in wanted)


@dataclass(frozen=True)
class Charter:
    idea: str
    title: str
    goal: str
    target_venue: str
    constraints: str
    budget_usd: float
    deadline_hours: float
    approval_points: tuple[ApprovalPoint, ...] = ("topic",)
    chat_language: str = "zh"
    report_language: str = "zh"
    paper_language: str = "en"
    approval_timeout_hours: float = 72.0
    on_timeout: TimeoutAction = "default"
    max_deep_searches: int = 2
    risk_notes: str = ""
    autonomy: Autonomy = "checkpoints"
    autonomy_reason: str = ""
    entry: Entry = "idea"
    # Hours between decision digests to the user; 0 turns them off.
    digest_hours: float = 24.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Charter:
        fields = dict(data)
        points = tuple(fields.get("approval_points", ("topic",)))
        if fields.get("autonomy") not in AUTONOMY_LEVELS:
            # Charters from before autonomy levels: the level their approval points imply.
            fields["autonomy"] = "checkpoints" if "topic" in points else "autonomous"
        fields["approval_points"] = with_required_points(
            points, cast(Autonomy, fields["autonomy"]))
        if fields.get("entry") not in ENTRIES:
            fields["entry"] = "idea"
        return cls(**fields)


CHARTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "goal", "target_venue", "constraints", "budget_usd",
                 "deadline_hours", "approval_points", "chat_language", "report_language",
                 "paper_language", "on_timeout", "risk_notes", "autonomy", "autonomy_reason",
                 "digest_hours"],
    "properties": {
        "title": {"type": "string"},
        "goal": {"type": "string"},
        "target_venue": {"type": "string"},
        "constraints": {"type": "string"},
        "budget_usd": {"type": "number"},
        "deadline_hours": {"type": "number"},
        "approval_points": {"type": "array",
                            "items": {"type": "string", "enum": list(APPROVAL_POINTS)}},
        "chat_language": {"type": "string", "enum": ["zh", "en"]},
        "report_language": {"type": "string", "enum": ["zh", "en"]},
        "paper_language": {"type": "string", "enum": ["zh", "en"]},
        "on_timeout": {"type": "string", "enum": ["default", "suspend"]},
        "risk_notes": {"type": "string"},
        "autonomy": {"type": "string", "enum": list(AUTONOMY_LEVELS)},
        "autonomy_reason": {"type": "string"},
        "digest_hours": {"type": "number"},
    },
}

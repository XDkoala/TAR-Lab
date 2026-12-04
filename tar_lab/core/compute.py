"""Rented compute (cloud GPUs): the provider interface, the spending gate and the ledger.

No cloud provider is connected yet. This module fixes what any adapter (RunPod, Modal, ...)
must provide and the rules the platform enforces around it, so adding one is a single class:

- :class:`Provider` quotes a :class:`GpuSpec`, launches a :class:`Lease`, reports its
  state and terminates it. Commands reach a lease over SSH (``Lease.ssh``) or the
  provider's own runner; that part comes with the first adapter.
- :func:`authorize` decides whether a launch may happen: the worst-case cost (price per
  hour × the lease's hard ``max_hours``) must fit both the project's remaining budget and
  the per-project cloud cap in ``compute.toml``, and by default every launch needs the
  user's approval.
- The ledger records ``compute.lease_started`` and ``compute.lease_ended``;
  :func:`compute_spend` turns them into dollars (an open lease accrues by the hour), which
  :func:`tar_lab.core.pricing.project_spend` adds to the project's spend.
  :func:`open_leases` lists leases never ended, so a runner can terminate them.

Configuration: ``$XDG_CONFIG_HOME/tar-lab/compute.toml`` (no secrets; provider API keys
belong in the environment or ``runner.env``)::

    provider = "none"            # "local" or a cloud adapter's name
    max_usd_per_project = 0.0    # cloud spend cap per project, on top of the budget check
    max_hours_per_lease = 4.0    # hard stop for every lease
    approval = "always"          # "always" | "above" (only above approval_usd) | "never"
    approval_usd = 0.0
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from . import machine
from .ledger import Event

LEASE_STARTED, LEASE_ENDED = "compute.lease_started", "compute.lease_ended"
Approval = Literal["always", "above", "never"]


class ComputeError(RuntimeError):
    pass


class NotConfigured(ComputeError):
    """No provider, or one whose adapter is not installed."""


@dataclass(frozen=True)
class GpuSpec:
    gpu: str  # e.g. "RTX 4090", "A100-80GB", "H100"; providers map their own names
    count: int = 1
    min_vram_gb: float = 0.0
    disk_gb: float = 50.0
    image: str = ""  # container image; empty = the provider's default CUDA image
    max_hours: float = 1.0  # hard stop; the lease is terminated after this


@dataclass(frozen=True)
class Quote:
    provider: str
    gpu: str
    usd_per_hour: float
    available: bool
    region: str = ""
    note: str = ""

    def worst_case(self, hours: float) -> float:
        return self.usd_per_hour * hours


@dataclass
class Lease:
    id: str
    provider: str
    spec: GpuSpec
    usd_per_hour: float
    started_at: str  # ISO UTC
    status: Literal["starting", "running", "ended", "failed"] = "starting"
    ssh: str = ""  # user@host:port once running
    meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Provider(Protocol):
    name: str

    def quote(self, spec: GpuSpec) -> list[Quote]: ...

    def launch(self, spec: GpuSpec, label: str) -> Lease: ...

    def status(self, lease_id: str) -> Lease: ...

    def terminate(self, lease_id: str) -> None: ...


class LocalProvider:
    """This machine's GPU, at no charge; launching returns the machine itself."""

    name = "local"

    def quote(self, spec: GpuSpec) -> list[Quote]:
        found = machine.gpus()
        match = [g for g in found if spec.gpu.lower() in g.lower()] or found
        return [Quote(self.name, g.split(",")[0].strip(), 0.0, True, "local") for g in match]

    def launch(self, spec: GpuSpec, label: str) -> Lease:
        if not machine.gpus():
            raise ComputeError("no local GPU")
        return Lease(f"local-{label}", self.name, spec, 0.0, _iso_now(), "running")

    def status(self, lease_id: str) -> Lease:
        raise ComputeError("local leases have no remote state")

    def terminate(self, lease_id: str) -> None:
        return None


# Adapters register here, e.g. ``PROVIDERS["runpod"] = RunPodProvider``.
PROVIDERS: dict[str, type] = {"local": LocalProvider}


@dataclass(frozen=True)
class Policy:
    provider: str = "none"
    max_usd_per_project: float = 0.0
    max_hours_per_lease: float = 4.0
    approval: Approval = "always"
    approval_usd: float = 0.0

    @classmethod
    def load(cls, path: Path | None = None) -> Policy:
        path = path or config_path()
        if not path.is_file():
            return cls()
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        policy = cls(**known)
        if policy.approval not in ("always", "above", "never"):
            raise ComputeError(f"{path}: approval must be always, above or never")
        return policy


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tar-lab" / "compute.toml"


def provider(policy: Policy) -> Provider:
    if policy.provider == "none":
        raise NotConfigured(f"no compute provider configured ({config_path()})")
    cls = PROVIDERS.get(policy.provider)
    if cls is None:
        raise NotConfigured(f"compute provider {policy.provider!r} has no adapter; "
                            f"available: {', '.join(sorted(PROVIDERS))}")
    return cls()


@dataclass(frozen=True)
class Authorization:
    allowed: bool
    needs_approval: bool
    worst_case_usd: float
    hours: float
    reasons: tuple[str, ...] = ()


def authorize(spec: GpuSpec, quote: Quote, policy: Policy, *, budget_left_usd: float,
              compute_spent_usd: float) -> Authorization:
    """May this lease start? Worst case = price × min(spec.max_hours, policy cap)."""
    hours = min(spec.max_hours, policy.max_hours_per_lease)
    cost = quote.worst_case(hours)
    reasons = []
    if not quote.available:
        reasons.append(f"{quote.gpu} is not available at {quote.provider}")
    if spec.max_hours > policy.max_hours_per_lease:
        reasons.append(f"lease capped at {policy.max_hours_per_lease:g} h "
                       f"(asked {spec.max_hours:g} h)")
    blocked = not quote.available
    if cost > budget_left_usd:
        blocked = True
        reasons.append(f"worst case ${cost:.2f} exceeds the ${budget_left_usd:.2f} left in "
                       "the project budget")
    if quote.usd_per_hour > 0 and compute_spent_usd + cost > policy.max_usd_per_project:
        blocked = True
        reasons.append(f"cloud spend would reach ${compute_spent_usd + cost:.2f}, above the "
                       f"${policy.max_usd_per_project:g} per-project cap in compute.toml")
    needs = cost > 0 and (policy.approval == "always" or
                          (policy.approval == "above" and cost > policy.approval_usd))
    return Authorization(not blocked, needs, cost, hours, tuple(reasons))


def _iso_now() -> str:
    from datetime import UTC

    return datetime.now(UTC).isoformat()


def started_payload(lease: Lease, order_id: str | None, auth: Authorization) -> dict[str, Any]:
    return {"lease": asdict(lease), "order_id": order_id, "max_hours": auth.hours,
            "worst_case_usd": auth.worst_case_usd}


def ended_payload(lease_id: str, hours: float, usd: float, reason: str) -> dict[str, Any]:
    return {"lease_id": lease_id, "hours": hours, "usd": usd, "reason": reason}


def open_leases(events: Iterable[Event]) -> list[Mapping[str, Any]]:
    started: dict[str, Mapping[str, Any]] = {}
    for e in events:
        if e.kind == LEASE_STARTED:
            started[e.payload["lease"]["id"]] = e.payload
        elif e.kind == LEASE_ENDED:
            started.pop(e.payload["lease_id"], None)
    return list(started.values())


def compute_spend(events: Iterable[Event], now: datetime) -> float:
    """Dollars on rented compute: ended leases as billed, open ones accrued until ``now``
    (never beyond their hard cap)."""
    usd, opened = 0.0, {}
    for e in events:
        if e.kind == LEASE_STARTED:
            opened[e.payload["lease"]["id"]] = e
        elif e.kind == LEASE_ENDED:
            opened.pop(e.payload["lease_id"], None)
            usd += float(e.payload.get("usd", 0.0))
    for e in opened.values():
        lease = e.payload["lease"]
        hours = max(0.0, (now - e.ts).total_seconds() / 3600)
        usd += lease["usd_per_hour"] * min(hours, float(e.payload.get("max_hours", hours)))
    return usd

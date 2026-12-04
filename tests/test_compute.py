from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tar_lab.core import compute as K
from tar_lab.core.ledger import Event
from tar_lab.core.pricing import project_spend

T0 = datetime(2026, 12, 4, 10, tzinfo=UTC)


def ev(seq: int, kind: str, payload: dict, at: datetime = T0) -> Event:
    return Event(seq, at, kind, None, payload)


class FakeCloud:
    name = "fake"

    def __init__(self) -> None:
        self.ended: list[str] = []

    def quote(self, spec: K.GpuSpec) -> list[K.Quote]:
        return [K.Quote(self.name, spec.gpu, 2.0, True)]

    def launch(self, spec: K.GpuSpec, label: str) -> K.Lease:
        return K.Lease(f"fake-{label}", self.name, spec, 2.0, T0.isoformat(), "running")

    def status(self, lease_id: str) -> K.Lease:
        raise K.ComputeError("n/a")

    def terminate(self, lease_id: str) -> None:
        self.ended.append(lease_id)


def test_fake_adapter_satisfies_the_protocol() -> None:
    assert isinstance(FakeCloud(), K.Provider) and isinstance(K.LocalProvider(), K.Provider)


def test_authorize_caps_hours_and_checks_both_budgets() -> None:
    policy = K.Policy("fake", max_usd_per_project=10, max_hours_per_lease=3)
    quote = K.Quote("fake", "A100", 2.0, True)
    ok = K.authorize(K.GpuSpec("A100", max_hours=8), quote, policy, budget_left_usd=20,
                     compute_spent_usd=0)
    assert ok.allowed and ok.needs_approval and ok.hours == 3 and ok.worst_case_usd == 6
    assert any("capped at 3 h" in r for r in ok.reasons)
    over_cap = K.authorize(K.GpuSpec("A100", max_hours=3), quote, policy,
                           budget_left_usd=20, compute_spent_usd=5)
    assert not over_cap.allowed and "per-project cap" in over_cap.reasons[0]
    broke = K.authorize(K.GpuSpec("A100", max_hours=3), quote, policy, budget_left_usd=5,
                        compute_spent_usd=0)
    assert not broke.allowed and "project budget" in broke.reasons[0]
    cheap = K.authorize(K.GpuSpec("A100", max_hours=1), quote,
                        K.Policy("fake", 10, 3, "above", 5), budget_left_usd=20,
                        compute_spent_usd=0)
    assert cheap.allowed and not cheap.needs_approval
    gone = K.authorize(K.GpuSpec("A100"), K.Quote("fake", "A100", 2.0, False), policy,
                       budget_left_usd=20, compute_spent_usd=0)
    assert not gone.allowed


def test_spend_accrues_open_leases_up_to_their_cap() -> None:
    spec = K.GpuSpec("A100", max_hours=2)
    lease = FakeCloud().launch(spec, "a")
    auth = K.Authorization(True, True, 4.0, 2.0)
    started = ev(1, K.LEASE_STARTED, K.started_payload(lease, "o1", auth))
    assert K.compute_spend([started], T0 + timedelta(hours=1)) == pytest.approx(2.0)
    assert K.compute_spend([started], T0 + timedelta(hours=9)) == pytest.approx(4.0)
    ended = ev(2, K.LEASE_ENDED, K.ended_payload(lease.id, 1.5, 3.0, "done"))
    assert K.compute_spend([started, ended], T0 + timedelta(hours=9)) == 3.0
    assert [p["lease"]["id"] for p in K.open_leases([started])] == ["fake-a"]
    assert K.open_leases([started, ended]) == []
    spend = project_spend([started, ended], {}, lambda e: e, "x", now=T0)
    assert spend.usd == spend.compute_usd == 3.0


def test_policy_file_and_provider_lookup(tmp_path: Path) -> None:
    assert K.Policy.load(tmp_path / "none.toml") == K.Policy()
    with pytest.raises(K.NotConfigured):
        K.provider(K.Policy())
    cfg = tmp_path / "compute.toml"
    cfg.write_text('provider = "runpod"\nmax_usd_per_project = 20\n', encoding="utf-8")
    policy = K.Policy.load(cfg)
    assert policy.max_usd_per_project == 20
    with pytest.raises(K.NotConfigured, match="no adapter"):
        K.provider(policy)
    assert isinstance(K.provider(K.Policy("local")), K.LocalProvider)
    cfg.write_text('approval = "sometimes"\n', encoding="utf-8")
    with pytest.raises(K.ComputeError):
        K.Policy.load(cfg)

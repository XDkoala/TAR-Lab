"""API list prices, used to express subscription usage as an equivalent dollar estimate.

Models served through an API profile (``tar_lab.integrations.api``) are priced from
``models.toml``, converted to dollars there; those prices take precedence."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from .ledger import Event, OrderState
from .workorder import Usage

# Older ledgers carry the intake's usage on intake.answers and project.charter.
MAIN_AGENT_USAGE = frozenset({"pi.decision", "pi.escalated", "intake.questions",
                              "intake.draft", "intake.answers", "project.charter",
                              "pi.memory", "memory.recalled", "memory.picked"})

# US dollars per million tokens: (uncached input, cached input, output).
# Source: https://developers.openai.com/api/docs/models/gpt-6.2-sol (checked 2026-12-04).
PRICES: dict[str, tuple[float, float, float]] = {
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
    # Kept for older ledgers. Source: https://developers.openai.com/api/docs/models/gpt-6.1-sol
    # (checked 2026-11-17).
    "gpt-6.1-sol": (2.00, 0.10, 10.00),
    # Source: `devin models` (Devin CLI 3000.14, checked 2026-11-21).
    "claude-opus-5-5-medium": (4.00, 0.20, 20.00),
    "claude-sonnet-5-5-medium": (2.00, 0.10, 10.00),
}


def estimate_usd(model: str, usage: Usage) -> float | None:
    """Dollar estimate of ``usage``; ``input_tokens`` includes the cached ones."""
    price = configured_price(model) or PRICES.get(model)
    if price is None:
        return None
    fresh = max(0, usage.input_tokens - usage.cached_input_tokens)
    return (fresh * price[0] + usage.cached_input_tokens * price[1]
            + usage.output_tokens * price[2]) / 1e6


def configured_price(model: str) -> tuple[float, float, float] | None:
    from tar_lab.integrations.api.config import cached

    p = cached().price_for(model)
    return None if p is None else (p.input, p.cached_input, p.output)


@dataclass(frozen=True)
class Spend:
    usd: float
    # Orders (ids) and main-agent calls (``main:<model>``) without a known price, counted $0.
    unpriced: tuple[str, ...]
    compute_usd: float = 0.0  # rented compute (cloud GPUs), included in ``usd``


def order_cost(state: OrderState, model: str) -> float | None:
    if state.result is not None and state.result.cost_usd is not None:
        return state.result.cost_usd
    return estimate_usd(model, state.usage)


def project_spend(events: Iterable[Event], orders: Mapping[str, OrderState],
                  model_of: Callable[[str], str], main_model: str,
                  now: datetime | None = None) -> Spend:
    """Estimated dollars spent: work orders, the main agent's own calls and rented
    compute (see ``tar_lab.core.compute``)."""
    from .compute import compute_spend

    events = list(events)
    usd, unpriced = 0.0, []
    for oid, state in orders.items():
        cost = order_cost(state, model_of(state.order.executor))
        if cost is None and state.usage.total_tokens:
            unpriced.append(oid)
        usd += cost or 0.0
    for e in events:
        if e.kind in MAIN_AGENT_USAGE and "usage" in e.payload:
            model = e.payload.get("model") or main_model  # older events name no model
            usage = Usage(**e.payload["usage"])
            cost = estimate_usd(model, usage)
            if cost is None and usage.total_tokens and f"main:{model}" not in unpriced:
                unpriced.append(f"main:{model}")
            usd += cost or 0.0
    compute = compute_spend(events, now or datetime.now(UTC))
    return Spend(usd + compute, tuple(unpriced), compute)

"""Yuki's own weekly limit on a ChatGPT plan account, from recorded token usage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yuki.model_runtime.profiles import ModelProfileCatalog
    from yuki.model_runtime.repository import ModelInvocationRepository


@dataclass(frozen=True, slots=True)
class PlanUsage:
    """This week's recorded use of one account, over every profile that names it."""

    credits: float
    limit: float | None
    unreported_calls: int
    week_start: datetime
    resets_at: datetime

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.credits >= self.limit


async def plan_usage(
    catalog: ModelProfileCatalog,
    invocations: ModelInvocationRepository,
    label: str,
    *,
    now: datetime | None = None,
) -> PlanUsage:
    account = catalog.oauth_accounts[label]
    start, end = account.week(now or datetime.now(UTC))
    rates = {
        profile.id: profile.credit_rates
        for profile in catalog.profiles.values()
        if profile.oauth_account == label and profile.credit_rates is not None
    }
    credits, unknown = await invocations.plan_usage_since(label, rates, start)
    return PlanUsage(credits, account.weekly_credit_limit, unknown, start, end)

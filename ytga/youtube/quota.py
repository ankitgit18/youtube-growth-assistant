"""Local accounting of YouTube Data API quota.

YouTube does not expose remaining quota through the API, so every call is
budgeted *before* it is made and recorded afterwards. The quota day follows
YouTube's reset at midnight Pacific Time. A reserve is held back so that
background discovery can never starve human-approved publishing.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from ..db.models import ApiQuotaUsage
from ..db.session import Database
from .errors import QuotaExceededError

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")

# Official unit costs (https://developers.google.com/youtube/v3/determine_quota_cost)
COSTS: dict[str, int] = {
    "search.list": 100,
    "videos.list": 1,
    "channels.list": 1,
    "playlistItems.list": 1,
    "commentThreads.list": 1,
    "comments.list": 1,
    "commentThreads.insert": 50,
}

PURPOSE_DISCOVERY = "discovery"
PURPOSE_PUBLISH = "publish"


def quota_day(now: datetime | None = None) -> date:
    now = now or datetime.now(tz=PACIFIC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo("UTC"))
    return now.astimezone(PACIFIC).date()


class QuotaManager:
    def __init__(self, db: Database, daily_limit: int = 10_000, publish_reserve: int = 1_000, clock=None):
        self.db = db
        self.daily_limit = daily_limit
        self.publish_reserve = min(publish_reserve, daily_limit)
        self._clock = clock or (lambda: datetime.now(tz=PACIFIC))

    def today(self) -> date:
        return quota_day(self._clock())

    def used_today(self) -> int:
        with self.db.session() as s:
            return int(s.scalar(select(func.coalesce(func.sum(ApiQuotaUsage.units), 0)).where(ApiQuotaUsage.quota_day == self.today())) or 0)

    def breakdown_today(self) -> dict[str, dict[str, int]]:
        with self.db.session() as s:
            rows = s.scalars(select(ApiQuotaUsage).where(ApiQuotaUsage.quota_day == self.today())).all()
            return {r.operation: {"units": r.units, "calls": r.calls} for r in rows}

    def remaining(self, purpose: str = PURPOSE_DISCOVERY) -> int:
        ceiling = self.daily_limit - (self.publish_reserve if purpose == PURPOSE_DISCOVERY else 0)
        return max(0, ceiling - self.used_today())

    def ensure(self, operation: str, purpose: str = PURPOSE_DISCOVERY, calls: int = 1) -> int:
        cost = COSTS.get(operation, 1) * calls
        if cost > self.remaining(purpose):
            raise QuotaExceededError(
                f"Local quota budget exhausted for {purpose}: need {cost} units for {operation}, "
                f"{self.remaining(purpose)} remaining today (resets midnight Pacific).",
                code="localQuotaBudget",
            )
        return cost

    def record(self, operation: str, calls: int = 1, units: int | None = None) -> None:
        units = COSTS.get(operation, 1) * calls if units is None else units
        day = self.today()
        with self.db.session() as s:
            row = s.scalar(select(ApiQuotaUsage).where(ApiQuotaUsage.quota_day == day, ApiQuotaUsage.operation == operation))
            if row is None:
                row = ApiQuotaUsage(quota_day=day, operation=operation, units=0, calls=0)
                s.add(row)
            row.units += units
            row.calls += calls

    def mark_exhausted(self) -> None:
        """YouTube said quotaExceeded: record the remainder so nothing else is attempted today."""
        left = self.daily_limit - self.used_today()
        if left > 0:
            self.record("youtube.quotaExceeded", calls=0, units=left)
            log.warning("YouTube reported quotaExceeded; local budget closed until Pacific midnight.")

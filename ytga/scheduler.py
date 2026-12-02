"""Pipeline runs: discovery → relevance scoring → drafting into the review queue.

Scheduled runs never publish. Publishing always requires a person to approve
and then explicitly publish each comment (dashboard or `ytga publish`).
"""
from __future__ import annotations

import logging
import signal
import time
from dataclasses import dataclass, field

from .app import AppContext
from .channels.service import ChannelService
from .youtube.errors import AuthRequiredError, QuotaExceededError, YouTubeError

log = logging.getLogger(__name__)


@dataclass
class PipelineReport:
    channels: dict[str, dict] = field(default_factory=dict)


def run_pipeline(app: AppContext, channel_slugs: list[str] | None = None, draft: bool = True,
                 max_keywords: int | None = None) -> PipelineReport:
    report = PipelineReport()
    with app.db.session() as s:
        slugs = [c.slug for c in ChannelService(s).list_channels(enabled_only=True)]
    if channel_slugs:
        slugs = [s for s in slugs if s in channel_slugs]
    for slug in slugs:
        entry: dict = {}
        try:
            d = app.discovery().run_channel(slug, max_keywords=max_keywords)
            entry["discovery"] = {"new": d.videos_new, "found": d.videos_found, "quota": d.quota_used,
                                  "status": d.status, "errors": d.errors}
            entry["relevance"] = app.relevance().score_channel(slug)
            if draft:
                entry["drafts"] = app.drafts().draft_channel(slug)
        except (QuotaExceededError, AuthRequiredError) as exc:
            entry["error"] = str(exc)
            log.error("Pipeline stopped for %s: %s", slug, exc)
        except YouTubeError as exc:
            entry["error"] = f"{exc.code}: {exc}"
            log.error("Pipeline error for %s: %s", slug, exc)
        report.channels[slug] = entry
    return report


class Scheduler:
    """Simple in-process interval scheduler (use Windows Task Scheduler / cron for unattended hosts)."""

    def __init__(self, app: AppContext, interval_minutes: int = 360, channel_slugs: list[str] | None = None,
                 max_keywords: int | None = None):
        self.app = app
        self.interval = max(15, interval_minutes) * 60
        self.channel_slugs = channel_slugs
        self.max_keywords = max_keywords
        self._stop = False

    def stop(self, *_):
        log.info("Scheduler stopping after current run")
        self._stop = True

    def run_forever(self, sleep=time.sleep, max_runs: int | None = None) -> int:
        try:
            signal.signal(signal.SIGINT, self.stop)
            signal.signal(signal.SIGTERM, self.stop)
        except ValueError:  # not in main thread
            pass
        runs = 0
        while not self._stop:
            started = time.monotonic()
            log.info("Scheduled pipeline run #%d", runs + 1)
            rep = run_pipeline(self.app, self.channel_slugs, draft=True, max_keywords=self.max_keywords)
            log.info("Run complete: %s", rep.channels)
            runs += 1
            if max_runs and runs >= max_runs:
                break
            remaining = self.interval - (time.monotonic() - started)
            while remaining > 0 and not self._stop:
                step = min(5, remaining)
                sleep(step)
                remaining -= step
        return runs

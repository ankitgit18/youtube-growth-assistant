"""Application wiring: one object that owns settings, DB, quota and API clients."""
from __future__ import annotations

import logging
from functools import cached_property

from .config import Settings, get_settings
from .db.models import Channel
from .db.session import Database
from .logging_setup import setup_logging
from .youtube.auth import OAuthManager, make_token_store
from .youtube.client import YouTubeClient, build_youtube_service
from .youtube.errors import AuthRequiredError, ChannelMismatchError
from .youtube.quota import QuotaManager

log = logging.getLogger(__name__)


class AppContext:
    def __init__(self, settings: Settings | None = None, db: Database | None = None, service_factory=None):
        self.settings = settings or get_settings()
        setup_logging(self.settings.log_level, self.settings.log_dir)
        self.db = db or Database(self.settings.database_url)
        # service_factory(credentials, api_key) -> googleapiclient resource; injectable for tests
        self._service_factory = service_factory or build_youtube_service

    @cached_property
    def quota(self) -> QuotaManager:
        return QuotaManager(self.db, self.settings.daily_quota, self.settings.quota_reserve_for_publishing)

    @cached_property
    def oauth(self) -> OAuthManager:
        store = make_token_store(self.settings.token_backend, self.settings.token_dir)
        return OAuthManager(self.settings.oauth_client_secrets, store, list(self.settings.scopes))

    # -------------------------------------------------------------- clients
    def discovery_client(self, channel: Channel | None = None) -> YouTubeClient:
        """Read-only client. Prefers the API key; falls back to the channel's OAuth token."""
        if self.settings.youtube_api_key:
            return YouTubeClient(self._service_factory(None, self.settings.youtube_api_key), self.quota)
        if channel is not None:
            return self.channel_client(channel)
        raise AuthRequiredError("Set YOUTUBE_API_KEY or authorize a channel for discovery.", code="noCredentials")

    def channel_client(self, channel: Channel) -> YouTubeClient:
        """OAuth client acting *as* the given channel (required for publishing)."""
        creds = self.oauth.load_credentials(channel.slug)
        return YouTubeClient(self._service_factory(creds, None), self.quota)

    def verify_channel_identity(self, channel: Channel, client: YouTubeClient) -> str:
        """Ensure the stored token really belongs to this channel (keeps channels separated)."""
        me = client.get_my_channel()
        if channel.youtube_channel_id and channel.youtube_channel_id != me.channel_id:
            raise ChannelMismatchError(
                f"Token for '{channel.slug}' belongs to YouTube channel {me.channel_id} ({me.title}), "
                f"but the configuration expects {channel.youtube_channel_id}. Re-run auth and pick the right channel.",
                code="channelMismatch",
            )
        return me.channel_id

    # ------------------------------------------------------------- services
    def discovery(self):
        from .discovery.engine import DiscoveryEngine

        return DiscoveryEngine(self.db, self.discovery_client)

    def relevance(self):
        from .relevance.engine import RelevanceEngine

        return RelevanceEngine(self.db)

    def drafts(self):
        from .comments.generator import CommentDraftService
        from .comments.templates import load_templates

        llm = None
        if self.settings.llm_enabled:
            try:
                from .comments.llm import ClaudeCommentDrafter

                llm = ClaudeCommentDrafter(self.settings.llm_model, self.settings.llm_fallbacks)
            except Exception as exc:  # missing package / credentials: fall back to templates
                log.warning("LLM drafting unavailable (%s); using templates", exc)
        return CommentDraftService(self.db, load_templates(self.settings.templates_file), llm, linker=self.linker())

    def review(self, reviewer: str = "local-user"):
        from .workflow.review import ReviewService

        return ReviewService(self.db, reviewer)

    def publisher(self):
        from .workflow.publisher import Publisher

        return Publisher(self.db, self.channel_client, self.settings.max_comments_per_channel_per_day,
                         self.settings.min_seconds_between_comments, verify_identity=self.verify_channel_identity,
                         max_link_share=self.settings.max_link_share)

    def own_videos(self):
        from .promotion.library import OwnVideoService

        return OwnVideoService(self.db, self.discovery_client)

    def linker(self):
        from .promotion.linker import LinkSuggester

        return LinkSuggester(self.db, self.settings.max_link_share, self.settings.max_links_per_own_video_per_week)

    def insights(self):
        from .insights.service import ContentInsightsService

        return ContentInsightsService(self.db, self.discovery_client)

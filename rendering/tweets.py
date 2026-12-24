"""Compatibility facade for tweet rendering and message construction."""

from __future__ import annotations

from functools import wraps

try:
    from ..shared import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        extract_external_links,
        file_uri,
        format_subscription_count,
        format_subscription_source,
        format_tweet_published,
        node_uin,
        restore_nitter_links,
    )
except ImportError:
    from shared import (
        TweetItem,
        TweetMedia,
        TweetQuote,
        extract_external_links,
        file_uri,
        format_subscription_count,
        format_subscription_source,
        format_tweet_published,
        node_uin,
        restore_nitter_links,
    )

try:
    from . import components, formatting, forward_nodes
    from .components import Image, Plain, Video
    from .formatting import TweetBatch, format_twitter_trends, render_source_label
    from .forward_nodes import Node, Nodes
except ImportError:
    from rendering import components, formatting, forward_nodes
    from rendering.components import Image, Plain, Video
    from rendering.formatting import (
        TweetBatch,
        format_twitter_trends,
        render_source_label,
    )
    from rendering.forward_nodes import Node, Nodes

# Keep import paths used by callers of the original module.
__all__ = [
    "TweetMessageRenderer",
    "TweetBatch",
    "format_twitter_trends",
    "render_source_label",
    "Image",
    "Node",
    "Nodes",
    "Plain",
    "Video",
    "TweetItem",
    "TweetMedia",
    "TweetQuote",
    "extract_external_links",
    "file_uri",
    "format_subscription_count",
    "format_subscription_source",
    "format_tweet_published",
    "node_uin",
    "restore_nitter_links",
]

_with_original_links = formatting._with_original_links


class _hybrid_summary_method:
    """Descriptor allowing a method to be called either on an instance (using
    instance.send_batch_summary_enabled) or on the class (defaulting to True
    unless send_batch_summary_enabled kwarg is explicitly provided)."""

    def __init__(self, func):
        self.func = func
        self.__name__ = func.__name__
        self.__doc__ = func.__doc__

    def __get__(self, instance, owner=None):
        target = instance if instance is not None else owner

        @wraps(self.func)
        def wrapper(*args, **kwargs):
            return self.func(target, *args, **kwargs)

        return wrapper


def _summary_enabled(target, override: bool | None) -> bool:
    if override is not None:
        return override
    return getattr(target, "send_batch_summary_enabled", True)


class TweetMessageRenderer:
    send_batch_summary_enabled: bool = True
    hide_media_text: bool = False

    def __init__(
        self,
        send_image_attachments: bool = True,
        send_video_attachments: bool = False,
        send_batch_summary_enabled: bool = True,
    ):
        self.send_image_attachments = send_image_attachments
        self.send_video_attachments = send_video_attachments
        self.send_batch_summary_enabled = send_batch_summary_enabled

    _source_node_name = staticmethod(forward_nodes._source_node_name)

    @classmethod
    def _author_node_identity(cls, username: str, tweet: TweetItem | None) -> str:
        return forward_nodes._author_node_identity(
            username, tweet, source_label=cls._source_node_name
        )

    build_nodes = forward_nodes.build_nodes
    build_nodes_for_uin = forward_nodes.build_nodes_for_uin
    build_merged_nodes_for_uin = forward_nodes.build_merged_nodes_for_uin
    build_merged_onebot_nodes_for_uin = forward_nodes.build_merged_onebot_nodes_for_uin
    build_video_node_components = forward_nodes.build_video_node_components
    build_onebot_nodes = forward_nodes.build_onebot_nodes
    raw_text = staticmethod(forward_nodes.raw_text)
    raw_media = staticmethod(forward_nodes.raw_media)
    _build_onebot_video_content = forward_nodes._build_onebot_video_content
    _build_onebot_tweet_content = forward_nodes._build_onebot_tweet_content

    build_direct_components = components.build_direct_components
    build_media_only_components = components.build_media_only_components
    build_merged_direct_components = components.build_merged_direct_components
    build_direct_tweet_components = components.build_direct_tweet_components
    _prepend_component_separator = staticmethod(components._prepend_component_separator)
    build_direct_image_items = components.build_direct_image_items
    build_direct_video_items = components.build_direct_video_items
    build_direct_image_components = components.build_direct_image_components
    build_direct_video_components = components.build_direct_video_components
    build_video_omitted_notice_components = (
        components.build_video_omitted_notice_components
    )
    build_image_send_failed_notice_components = (
        components.build_image_send_failed_notice_components
    )
    build_components = components.build_components

    format_batch_summary = staticmethod(formatting.format_batch_summary)
    display_username = staticmethod(formatting.display_username)
    _tweet_heading = staticmethod(formatting.tweet_heading)
    _format_tweet_header = staticmethod(formatting.format_tweet_header)
    _format_tweet_quote = staticmethod(formatting.format_tweet_quote)
    _video_not_sent_notice = staticmethod(formatting.video_not_sent_notice)
    _is_blank_tweet_body = staticmethod(formatting.is_blank_tweet_body)
    qq_official_markdown_text = staticmethod(formatting.qq_official_markdown_text)
    _split_url_trailing_punctuation = staticmethod(
        formatting.split_url_trailing_punctuation
    )
    qq_official_markdown_link = staticmethod(formatting.qq_official_markdown_link)
    telegram_markdown_text = staticmethod(formatting.telegram_markdown_text)
    telegram_markdown_link = staticmethod(formatting.telegram_markdown_link)
    telegram_tweet_header = staticmethod(formatting.telegram_tweet_header)
    format_notices = staticmethod(formatting.format_notices)
    format_media_summary = staticmethod(formatting.format_media_summary)
    format_instance_label = staticmethod(formatting.format_instance_label)

    def format_plain(
        self,
        username: str,
        instance: str,
        tweets: list[TweetItem],
        start_index: int = 1,
        notices: list[str] | None = None,
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> str:
        return formatting.format_plain(
            username,
            instance,
            tweets,
            start_index=start_index,
            notices=notices,
            group_label=group_label,
            header_text=header_text,
            batch_summary=batch_summary,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            send_batch_summary_enabled=self.send_batch_summary_enabled,
            hide_media_text=self.hide_media_text,
        )

    def format_merged_plain(
        self,
        batches: list[TweetBatch],
        start_index: int = 1,
        group_label: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
    ) -> str:
        return formatting.format_merged_plain(
            batches,
            start_index=start_index,
            group_label=group_label,
            batch_summary=batch_summary,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            send_batch_summary_enabled=self.send_batch_summary_enabled,
            hide_media_text=self.hide_media_text,
        )

    @_hybrid_summary_method
    def format_merged_header(
        target,
        batches: list[TweetBatch],
        group_label: str = "",
        batch_summary: str = "",
        *,
        send_batch_summary_enabled: bool | None = None,
    ) -> str:
        return formatting.format_merged_header(
            batches,
            group_label=group_label,
            batch_summary=batch_summary,
            send_batch_summary_enabled=_summary_enabled(
                target, send_batch_summary_enabled
            ),
        )

    @_hybrid_summary_method
    def format_tweet_with_source(
        target,
        index: int,
        username: str,
        tweet: TweetItem,
        source: str = "",
        *,
        send_batch_summary_enabled: bool | None = None,
        **kwargs,
    ) -> str:
        return formatting.format_tweet_with_source(
            index,
            username,
            tweet,
            source=source,
            send_batch_summary_enabled=_summary_enabled(
                target, send_batch_summary_enabled
            ),
            **kwargs,
        )

    @_hybrid_summary_method
    def format_tweet(
        target,
        index: int,
        username: str,
        tweet: TweetItem,
        source: str = "",
        *,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        send_batch_summary_enabled: bool | None = None,
        video_notice: str = "",
    ) -> str:
        return formatting.format_tweet(
            index,
            username,
            tweet,
            source=source,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            send_batch_summary_enabled=_summary_enabled(
                target, send_batch_summary_enabled
            ),
            video_notice=video_notice,
        )

    @_hybrid_summary_method
    def format_video_attachment_text(
        target,
        index: int,
        username: str,
        tweet: TweetItem,
        source: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        send_batch_summary_enabled: bool | None = None,
    ) -> str:
        return formatting.format_video_attachment_text(
            index,
            username,
            tweet,
            source=source,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            send_batch_summary_enabled=_summary_enabled(
                target, send_batch_summary_enabled
            ),
            hide_media_text=getattr(target, "hide_media_text", False),
        )

    @_hybrid_summary_method
    def format_header(
        target,
        username: str,
        instance: str,
        tweet_count: int,
        notices: list[str] | None = None,
        group_label: str = "",
        header_text: str = "",
        batch_summary: str = "",
        media_only: bool = False,
        omit_status_url: bool = True,
        hide_original_when_translated: bool = False,
        link_style: str = "plain",
        *,
        send_batch_summary_enabled: bool | None = None,
    ) -> str:
        return formatting.format_header(
            username,
            instance,
            tweet_count,
            notices=notices,
            group_label=group_label,
            header_text=header_text,
            batch_summary=batch_summary,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
            send_batch_summary_enabled=_summary_enabled(
                target, send_batch_summary_enabled
            ),
        )

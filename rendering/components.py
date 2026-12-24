"""AstrBot message components shared by direct delivery and forward nodes."""

from __future__ import annotations

try:
    from astrbot.api.message_components import Image, Plain, Video
except ImportError:
    from astrbot.core.message.components import Image, Plain, Video

try:
    from ..shared import TweetItem
except ImportError:
    from shared import TweetItem

try:
    from .formatting import (
        TweetBatch,
        display_username,
        qq_official_markdown_text,
        telegram_tweet_header,
    )
except ImportError:
    from rendering.formatting import (
        TweetBatch,
        display_username,
        qq_official_markdown_text,
        telegram_tweet_header,
    )


def build_direct_components(
    self,
    username: str,
    instance: str,
    tweets: list[TweetItem],
    start_index: int = 1,
    exclude_videos: bool = False,
    include_videos: bool = True,
    include_images: bool = True,
    notices: list[str] | None = None,
    group_label: str = "",
    header_text: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    components = []
    header = self.format_header(
        username,
        instance,
        len(tweets),
        notices,
        group_label,
        header_text,
        batch_summary,
        media_only=media_only,
        link_style=link_style,
    )
    if header:
        components.append(Plain(header))
    for offset, tweet in enumerate(tweets):
        index = start_index + offset
        tweet_components = self.build_direct_tweet_components(
            index,
            username,
            tweet,
            source=instance,
            exclude_videos=exclude_videos,
            include_videos=include_videos,
            include_images=include_images,
            media_only=media_only,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )
        self._prepend_component_separator(tweet_components, bool(components))
        components.extend(tweet_components)
    return components


def build_media_only_components(
    self,
    username: str,
    tweet: TweetItem,
    *,
    exclude_videos: bool = False,
    include_videos: bool = True,
    include_images: bool = True,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    """Render only the author marker and successfully prepared media."""
    author_name = display_username(username, tweet)
    author = f"@{author_name}" if author_name else "@unknown"
    status_url = (tweet.x_url or tweet.link or "").strip()
    if link_style == "qq_official_md":
        author = f"**{qq_official_markdown_text(author)}**"
    elif link_style == "telegram_md":
        author = telegram_tweet_header(author, "" if omit_status_url else status_url)
    components = [] if self.hide_media_text else [Plain(author)]
    for media in tweet.media:
        if not media.path:
            continue
        if media.is_image and self.send_image_attachments and include_images:
            components.append(Image.fromFileSystem(str(media.path)))
        elif (
            media.is_video
            and self.send_video_attachments
            and include_videos
            and not exclude_videos
        ):
            components.append(Video.fromFileSystem(str(media.path)))
    return components


def build_merged_direct_components(
    self,
    batches: list[TweetBatch],
    start_index: int = 1,
    exclude_videos: bool = False,
    group_label: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    components = []
    header = self.format_merged_header(batches, group_label, batch_summary)
    if header:
        components.append(Plain(header))
    index = start_index
    for username, instance, tweets in batches:
        for tweet in tweets:
            tweet_components = self.build_direct_tweet_components(
                index,
                username,
                tweet,
                source=instance,
                exclude_videos=exclude_videos,
                include_images=True,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
            )
            self._prepend_component_separator(tweet_components, bool(components))
            components.extend(tweet_components)
            index += 1
    return components


def build_direct_tweet_components(
    self,
    index: int,
    username: str,
    tweet: TweetItem,
    source: str = "",
    exclude_videos: bool = False,
    include_videos: bool = True,
    include_images: bool = True,
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    components = self.build_components(
        index,
        username,
        tweet,
        source=source,
        exclude_videos=exclude_videos,
        include_videos=include_videos,
        include_images=include_images,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
    )
    return components


def _prepend_component_separator(components, needed: bool) -> None:
    if not needed or not components or not isinstance(components[0], Plain):
        return
    if components[0].text:
        components[0].text = "\n\n" + components[0].text


def build_direct_image_items(self, tweets: list[TweetItem]):
    """``(media, component)`` pairs.

    Delivery needs the ``TweetMedia`` alongside the component so it can rebuild
    a failed item at another wire encoding.
    """
    if not self.send_image_attachments:
        return []
    return [
        (media, Image.fromFileSystem(str(media.path)))
        for tweet in tweets
        for media in tweet.media
        if media.path and media.is_image
    ]


def build_direct_video_items(self, tweets: list[TweetItem]):
    if not self.send_video_attachments:
        return []
    return [
        (media, Video.fromFileSystem(str(media.path)))
        for tweet in tweets
        for media in tweet.media
        if media.path and media.is_video
    ]


def build_direct_image_components(self, tweets: list[TweetItem]):
    return [component for _media, component in self.build_direct_image_items(tweets)]


def build_direct_video_components(self, tweets: list[TweetItem]):
    return [component for _media, component in self.build_direct_video_items(tweets)]


def build_video_omitted_notice_components(self, tweets: list[TweetItem]):
    lines = []
    seen_links = set()
    for tweet in tweets:
        if not any(media.path and media.is_video for media in tweet.media):
            continue
        original_link = tweet.x_url or tweet.link
        if original_link in seen_links:
            continue
        seen_links.add(original_link)
        lines.append("视频/GIF 附件发送失败，本次已省略。")
    if not lines:
        return []
    return [Plain("\n".join(lines))]


def build_image_send_failed_notice_components(
    self,
    tweets: list[TweetItem],
    *,
    rejected: bool = False,
    omit_status_url: bool = True,
):
    """图片已下好但发不出去时的事后提示。

    正文在图片之前就发出去了，警告写不进正文，只能补一条消息。
    ``rejected`` 表示命中平台拒收签名（见
    ``TweetSender._is_content_rejected_error``），措辞据此区分。

    链接遵循 ``omit_status_url``，独立提示也不应绕过该设置。
    """
    lines: list[str] = []
    seen_links: set[str] = set()
    for tweet in tweets:
        if not any(media.path and media.is_image for media in tweet.media):
            continue
        link = (tweet.x_url or tweet.link or "").strip()
        if link in seen_links:
            continue
        seen_links.add(link)
        head = "⚠️ 图片可能被平台风控拦截，未能发送" if rejected else "⚠️ 图片发送失败"
        if omit_status_url or not link:
            lines.append(f"{head}。")
        else:
            lines.append(f"{head}，可点开原帖查看：{link}")
    if not lines:
        return []
    return [Plain("\n".join(lines))]


def build_components(
    self,
    index: int,
    username: str,
    tweet: TweetItem,
    source: str = "",
    exclude_videos: bool = False,
    include_videos: bool = True,
    include_images: bool = True,
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    if media_only:
        return self.build_media_only_components(
            username,
            tweet,
            exclude_videos=exclude_videos,
            include_videos=include_videos,
            include_images=include_images,
            omit_status_url=omit_status_url,
            hide_original_when_translated=hide_original_when_translated,
            link_style=link_style,
        )

    text = self.format_tweet_with_source(
        index,
        username,
        tweet,
        source,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
        video_notice=self._video_not_sent_notice(
            tweet,
            exclude_videos=exclude_videos,
            video_enabled=self.send_video_attachments,
        ),
    )
    components = [Plain(text)]
    for media in tweet.media:
        if not media.path:
            continue
        if media.is_video and (
            exclude_videos or not self.send_video_attachments or not include_videos
        ):
            continue
        if media.is_image and self.send_image_attachments and include_images:
            components.append(Image.fromFileSystem(str(media.path)))
        elif media.is_video:
            components.append(Video.fromFileSystem(str(media.path)))
    return components

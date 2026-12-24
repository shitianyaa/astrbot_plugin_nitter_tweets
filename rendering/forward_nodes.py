"""AstrBot and raw OneBot forward nodes. Builders bind to the renderer facade."""

from __future__ import annotations

from collections.abc import Callable

try:
    from astrbot.api.message_components import Node, Nodes, Plain, Video
except ImportError:
    from astrbot.core.message.components import Node, Nodes, Plain, Video

try:
    from ..shared import TweetItem, TweetMedia, file_uri, node_uin
except ImportError:
    from shared import TweetItem, TweetMedia, file_uri, node_uin

try:
    from .formatting import TweetBatch, display_username, render_source_label
except ImportError:
    from rendering.formatting import TweetBatch, display_username, render_source_label


_source_node_name = render_source_label


def _author_node_identity(
    username: str,
    tweet: TweetItem | None,
    *,
    source_label: Callable[[str], str] = render_source_label,
) -> str:
    """uin/nickname for a per-tweet forward node: the tweet's real author.

    Tag/List batches mix authors, so derive the handle from the tweet link
    when available and fall back to the group identity otherwise.
    """
    from_link = ""
    if tweet is not None:
        from_link = (getattr(tweet, "username", None) or "").strip().lstrip("@")
    if from_link:
        return f"@{from_link}"
    return source_label(username)


def build_nodes(
    self,
    event,
    username: str,
    instance: str,
    tweets: list[TweetItem],
    start_index: int = 1,
    exclude_videos: bool = False,
    notices: list[str] | None = None,
    group_label: str = "",
    header_text: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    return self.build_nodes_for_uin(
        node_uin(event),
        username,
        instance,
        tweets,
        start_index=start_index,
        exclude_videos=exclude_videos,
        notices=notices,
        group_label=group_label,
        header_text=header_text,
        batch_summary=batch_summary,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
    )


def build_nodes_for_uin(
    self,
    uin,
    username: str,
    instance: str,
    tweets: list[TweetItem],
    start_index: int = 1,
    exclude_videos: bool = False,
    notices: list[str] | None = None,
    group_label: str = "",
    header_text: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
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
    return _astrbot_nodes(
        self,
        uin,
        header,
        [(username, instance, tweets)],
        start_index=start_index,
        exclude_videos=exclude_videos,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
    )


def build_merged_nodes_for_uin(
    self,
    uin,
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
    header = self.format_merged_header(batches, group_label, batch_summary)
    return _astrbot_nodes(
        self,
        uin,
        header,
        batches,
        start_index=start_index,
        exclude_videos=exclude_videos,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
    )


def _astrbot_nodes(
    self,
    uin,
    header: str,
    batches: list[TweetBatch],
    start_index: int = 1,
    exclude_videos: bool = False,
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    nodes = Nodes([])
    if header:
        nodes.nodes.append(Node(uin=str(uin), name="Nitter", content=[Plain(header)]))

    index = start_index
    for username, instance, tweets in batches:
        for tweet in tweets:
            identity = self._author_node_identity(username, tweet)
            # Images ride in the tweet node; videos keep their own node below.
            nodes.nodes.append(
                Node(
                    uin=identity,
                    name=identity,
                    content=self.build_components(
                        index,
                        username,
                        tweet,
                        source=instance,
                        exclude_videos=exclude_videos,
                        include_videos=False,
                        include_images=True,
                        media_only=media_only,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                        link_style=link_style,
                    ),
                )
            )
            if not exclude_videos and self.send_video_attachments:
                for media in tweet.media:
                    if media.path and media.is_video:
                        nodes.nodes.append(
                            Node(
                                uin=identity,
                                name=identity,
                                content=self.build_video_node_components(
                                    index,
                                    username,
                                    tweet,
                                    media,
                                    source=instance,
                                    media_only=media_only,
                                    omit_status_url=omit_status_url,
                                    hide_original_when_translated=hide_original_when_translated,
                                    link_style=link_style,
                                ),
                            )
                        )
            index += 1
    if self.hide_media_text:
        nodes.nodes = [node for node in nodes.nodes if node.content]
    return nodes


def build_onebot_nodes(
    self,
    event,
    username: str,
    instance: str,
    tweets: list[TweetItem],
    start_index: int = 1,
    exclude_videos: bool = False,
    notices: list[str] | None = None,
    group_label: str = "",
    header_text: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    media_segment_builder=None,
) -> list[dict]:
    uin = str(node_uin(event))
    header = self.format_header(
        username,
        instance,
        len(tweets),
        notices,
        group_label,
        header_text,
        media_only=media_only,
        link_style=link_style,
    )
    return _onebot_nodes(
        self,
        uin,
        header,
        [(username, instance, tweets)],
        start_index=start_index,
        exclude_videos=exclude_videos,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
        media_segment_builder=media_segment_builder,
    )


def build_merged_onebot_nodes_for_uin(
    self,
    uin,
    batches: list[TweetBatch],
    start_index: int = 1,
    exclude_videos: bool = False,
    group_label: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    media_segment_builder=None,
) -> list[dict]:
    header = self.format_merged_header(batches, group_label, batch_summary)
    return _onebot_nodes(
        self,
        uin,
        header,
        batches,
        start_index=start_index,
        exclude_videos=exclude_videos,
        media_only=media_only,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
        media_segment_builder=media_segment_builder,
    )


def _onebot_nodes(
    self,
    uin,
    header: str,
    batches: list[TweetBatch],
    start_index: int = 1,
    exclude_videos: bool = False,
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    media_segment_builder=None,
) -> list[dict]:
    items = []
    if header:
        items.append(
            {
                "name": "Nitter",
                "uin": str(uin),
                "content": [self.raw_text(header)],
            }
        )

    index = start_index
    for username, instance, tweets in batches:
        for tweet in tweets:
            identity = self._author_node_identity(username, tweet)
            # Images ride in the tweet node; videos keep their own node below.
            content = self._build_onebot_tweet_content(
                index,
                username,
                instance,
                tweet,
                exclude_videos=exclude_videos,
                include_videos=False,
                include_images=True,
                media_only=media_only,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                segment_builder=media_segment_builder,
            )
            items.append(
                {
                    "name": identity,
                    "uin": identity,
                    "content": content,
                }
            )
            if not exclude_videos and self.send_video_attachments:
                for media in tweet.media:
                    if media.path and media.is_video:
                        items.append(
                            {
                                "name": identity,
                                "uin": identity,
                                "content": self._build_onebot_video_content(
                                    index,
                                    username,
                                    tweet,
                                    media,
                                    source=instance,
                                    media_only=media_only,
                                    omit_status_url=omit_status_url,
                                    hide_original_when_translated=hide_original_when_translated,
                                    link_style=link_style,
                                    segment_builder=media_segment_builder,
                                ),
                            }
                        )
            index += 1

    return [
        {
            "type": "node",
            "data": {
                "user_id": item["uin"],
                "nickname": item["name"],
                "content": item["content"],
            },
        }
        for item in items
        if item["content"]
    ]


def build_video_node_components(
    self,
    index: int,
    username: str,
    tweet: TweetItem,
    media: TweetMedia,
    source: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
):
    return [Video.fromFileSystem(str(media.path))]


def raw_text(text: str) -> dict:
    return {"type": "text", "data": {"text": text}}


def raw_media(media: TweetMedia, segment_builder=None) -> dict:
    """Build one OneBot media segment.

    ``segment_builder`` lets ``delivery/`` swap the wire encoding (base64 or a
    backend-fetchable URL) without this module importing the delivery layer.
    Returning ``None`` from it falls back to the local-path segment.
    """
    if segment_builder is not None:
        segment = segment_builder(media)
        if segment is not None:
            return segment
    uri = file_uri(media.path)
    if media.is_image:
        return {"type": "image", "data": {"file": uri}}
    return {"type": "video", "data": {"file": uri}}


def _build_onebot_video_content(
    self,
    index: int,
    username: str,
    tweet: TweetItem,
    media: TweetMedia,
    source: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    segment_builder=None,
) -> list[dict]:
    return [self.raw_media(media, segment_builder)]


def _build_onebot_tweet_content(
    self,
    index: int,
    username: str,
    instance: str,
    tweet: TweetItem,
    exclude_videos: bool = False,
    include_videos: bool = True,
    include_images: bool = True,
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    segment_builder=None,
) -> list[dict]:
    if media_only:
        content = (
            []
            if self.hide_media_text
            else [self.raw_text(f"@{display_username(username, tweet)}")]
        )
    else:
        content = [
            self.raw_text(
                self.format_tweet_with_source(
                    index,
                    username,
                    tweet,
                    instance,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    video_notice=self._video_not_sent_notice(
                        tweet, exclude_videos=exclude_videos
                    ),
                )
            )
        ]
    for media in tweet.media:
        if not media.path:
            continue
        if (
            media.is_image
            and self.send_image_attachments
            and include_images
            or (
                media.is_video
                and self.send_video_attachments
                and not exclude_videos
                and include_videos
            )
        ):
            content.append(self.raw_media(media, segment_builder))
    return content

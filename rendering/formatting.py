"""Pure tweet, batch, platform Markdown and trend formatting."""

from __future__ import annotations

import re
from urllib.parse import urlparse

try:
    from ..shared import (
        TweetItem,
        TweetQuote,
        extract_external_links,
        format_subscription_count,
        format_subscription_source,
        format_tweet_published,
        restore_nitter_links,
    )
except ImportError:
    from shared import (
        TweetItem,
        TweetQuote,
        extract_external_links,
        format_subscription_count,
        format_subscription_source,
        format_tweet_published,
        restore_nitter_links,
    )


TweetBatch = tuple[str, str, list[TweetItem]]

_QQ_OFFICIAL_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_QQ_OFFICIAL_URL_TRAILING_PUNCTUATION = frozenset(".,;:!?)]}。、！）；：，》《？")
# Renders as nothing, but breaks up a syntax run that must not be recognised.
_ZERO_WIDTH_SPACE = "\u200b"


def _with_original_links(translation: str, original: str) -> str:
    # The model never sees URLs. Restore them per source, after deduplication.
    existing = set(extract_external_links(translation))
    missing = [url for url in extract_external_links(original) if url not in existing]
    return "\n".join([translation, *missing])


def render_source_label(username: str) -> str:
    """Render internal tag/List keys without exposing their storage prefix."""
    raw = str(username or "").strip()
    if raw.lower().startswith(("q:", "list:")):
        return format_subscription_source(raw)
    return f"@{raw.lstrip('@')}" if raw else "@unknown"


def format_plain(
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
    *,
    send_batch_summary_enabled: bool = True,
    hide_media_text: bool = False,
) -> str:
    if media_only and hide_media_text:
        return ""
    # format_header already embeds notices when media_only is false.
    blocks = []
    header = format_header(
        username,
        instance,
        len(tweets),
        notices,
        group_label,
        header_text,
        batch_summary,
        media_only=media_only,
        link_style=link_style,
        send_batch_summary_enabled=send_batch_summary_enabled,
    )
    if header:
        blocks.append(header)
    blocks.extend(
        (
            render_source_label(username)
            if media_only
            else format_tweet_with_source(
                start_index + offset,
                username,
                tweet,
                instance,
                omit_status_url=omit_status_url,
                hide_original_when_translated=hide_original_when_translated,
                link_style=link_style,
                send_batch_summary_enabled=send_batch_summary_enabled,
            )
        )
        for offset, tweet in enumerate(tweets)
    )
    return "\n\n".join(block for block in blocks if block)


def format_merged_plain(
    batches: list[TweetBatch],
    start_index: int = 1,
    group_label: str = "",
    batch_summary: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    *,
    send_batch_summary_enabled: bool = True,
    hide_media_text: bool = False,
) -> str:
    if media_only and hide_media_text:
        return ""
    blocks = []
    header = format_merged_header(
        batches,
        group_label,
        batch_summary,
        send_batch_summary_enabled=send_batch_summary_enabled,
    )
    if header:
        blocks.append(header)
    index = start_index
    for username, instance, tweets in batches:
        for tweet in tweets:
            blocks.append(
                render_source_label(username)
                if media_only
                else format_tweet_with_source(
                    index,
                    username,
                    tweet,
                    instance,
                    omit_status_url=omit_status_url,
                    hide_original_when_translated=hide_original_when_translated,
                    link_style=link_style,
                    send_batch_summary_enabled=send_batch_summary_enabled,
                )
            )
            index += 1
    return "\n\n".join(block for block in blocks if block)


def format_merged_header(
    batches: list[TweetBatch],
    group_label: str = "",
    batch_summary: str = "",
    *,
    send_batch_summary_enabled: bool = True,
) -> str:
    if not send_batch_summary_enabled:
        return ""
    if batch_summary.strip():
        return batch_summary.strip()
    group_type = "blogger"
    keys = [str(username or "").strip().lower() for username, _, _ in batches]
    if any(key.startswith("q:") for key in keys):
        group_type = "tag"
    elif any(key.startswith("list:") for key in keys):
        group_type = "list"
    return format_batch_summary(batches, group_label, group_type=group_type)


def format_batch_summary(
    batches: list[TweetBatch],
    group_label: str = "",
    action_text: str = "本次检查发现",
    group_type: str = "blogger",
) -> str:
    total = sum(len(tweets) for _, _, tweets in batches)
    counts: dict[str, int] = {}
    for username, _, tweets in batches:
        counts[username] = counts.get(username, 0) + len(tweets)
    subscription_count = format_subscription_count(len(counts), group_type)
    if group_label:
        return f"📬 {group_label} · {subscription_count} · {total} 条新推文"
    return f"📬 {subscription_count} · {total} 条新推文"


def format_tweet_with_source(
    index: int,
    username: str,
    tweet: TweetItem,
    source: str = "",
    *,
    send_batch_summary_enabled: bool = True,
    **kwargs,
) -> str:
    return format_tweet(
        index,
        username,
        tweet,
        source=source,
        send_batch_summary_enabled=send_batch_summary_enabled,
        **kwargs,
    )


def display_username(username: str, tweet: TweetItem | None = None) -> str:
    """Prefer real author from tweet link; batch key may be a search query."""
    from_link = ""
    if tweet is not None:
        from_link = (getattr(tweet, "username", None) or "").strip().lstrip("@")
    key = str(username or "").strip()
    # Tag schedule keys: q:...
    if key.lower().startswith("q:"):
        return from_link or key[2:].lstrip("#") or key
    # Manual /推文搜索 passes raw query as username.
    if (
        key.startswith("#")
        or (" " in key)
        or (key and not re.fullmatch(r"[A-Za-z0-9_]{1,15}", key.lstrip("@")))
    ):
        return from_link or key.lstrip("@")
    return from_link or key.lstrip("@")


def format_tweet(
    index: int,
    username: str,
    tweet: TweetItem,
    source: str = "",
    *,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    send_batch_summary_enabled: bool = True,
    video_notice: str = "",
) -> str:
    visible_url = "" if omit_status_url else (tweet.x_url or tweet.link or "").strip()
    author = display_username(username, tweet)
    author_label = f"@{author}" if author else "@unknown"
    quoted_tweet = getattr(tweet, "quote", None)
    is_qq_official_md = link_style == "qq_official_md"
    markdown = link_style in {"qq_official_md", "telegram_md"}
    translation = restore_nitter_links(tweet.translation or "", source or "").strip()
    original_text = restore_nitter_links(tweet.text, source or "").strip()
    if is_blank_tweet_body(original_text):
        original_text = ""

    if translation == original_text:
        translation = ""

    blocks = [
        format_tweet_header(
            author_label, tweet, link_style, translated=bool(translation)
        )
    ]
    partial = getattr(tweet, "translation_partial", False)
    hide_body = hide_original_when_translated and partial is not None
    body = translation or original_text
    if translation and hide_body and partial:
        body = _with_original_links(translation, original_text)
    if body:
        blocks.append(qq_official_markdown_text(body) if is_qq_official_md else body)
    if translation and original_text and not hide_body:
        original = (
            qq_official_markdown_text(original_text)
            if is_qq_official_md
            else original_text
        )
        blocks.append(f"**原文**\n\n{original}" if markdown else f"原文\n{original}")

    if quoted_tweet:
        blocks.append(
            format_tweet_quote(
                quoted_tweet,
                link_style=link_style,
                hide_original=hide_original_when_translated,
            )
        )

    if tweet.ai_warnings:
        warns = "\n".join(
            f"- {qq_official_markdown_text(w)}" if is_qq_official_md else f"- {w}"
            for w in tweet.ai_warnings
            if w
        )
        if warns:
            blocks.append("⚠️\n" + warns)

    if tweet.media_warnings:
        processed_warns = []
        for w in tweet.media_warnings:
            msg = str(w or "").strip()
            if msg:
                processed_warns.append(
                    qq_official_markdown_text(msg) if is_qq_official_md else msg
                )
        if processed_warns:
            warns = "\n".join(f"- {w}" for w in processed_warns)
            blocks.append("⚠️\n" + warns)

    if video_notice:
        blocks.append(video_notice)

    if send_batch_summary_enabled:
        media_summary = format_media_summary(tweet)
        if media_summary:
            blocks.append(media_summary)

    if visible_url and markdown:
        render_link = (
            qq_official_markdown_link if is_qq_official_md else telegram_markdown_link
        )
        links = [render_link("查看本帖" if quoted_tweet else "查看原帖", visible_url)]
        if quoted_tweet and quoted_tweet.url.strip():
            links.append(render_link("查看引用", quoted_tweet.url))
        blocks.append(" · ".join(links))
    elif visible_url:
        blocks.append(visible_url)

    return "\n\n".join(blocks)


def tweet_heading(text: str, link_style: str) -> str:
    if link_style == "qq_official_md":
        return f"**{qq_official_markdown_text(text)}**"
    if link_style == "telegram_md":
        return f"**{telegram_markdown_text(text)}**"
    return text


def format_tweet_header(
    author: str, tweet: TweetItem, link_style: str, *, translated: bool
) -> str:
    heading = tweet_heading
    fields = [heading(author, link_style)]
    published = format_tweet_published(str(tweet.published or ""))
    if published:
        # Keep the stored timestamp intact for history and scheduling.
        if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", published):
            published = published[:-3]
        fields.append(published)
    if translated:
        fields.append("译文")
    header = " · ".join(fields)
    if not getattr(tweet, "is_retweet", False):
        return header

    reposter = getattr(tweet, "reposted_by", "")
    name = heading(f"@{reposter}", link_style) + " " if reposter else ""
    line_break = "  \n" if link_style in {"telegram_md", "qq_official_md"} else "\n"
    return f"🔁 {name}转推{line_break}{header}"


def format_tweet_quote(
    quote: TweetQuote, *, link_style: str, hide_original: bool = False
) -> str:
    title = "引用" + (f" @{quote.username}" if quote.username else "")
    if not quote.username and not quote.text.strip() and quote.url:
        title = "引用（未获取到正文）"
    original = quote.text.strip()
    body = original
    translation = quote.translation.strip()
    if translation and translation != original and original:
        title += " · 译文"
        body = translation
        if not hide_original:
            body += f"\n\n原文\n{original}"
        elif quote.translation_partial:
            body = _with_original_links(translation, original)
    title = tweet_heading(title, link_style)
    if not body:
        return title
    if link_style == "qq_official_md":
        body = qq_official_markdown_text(body)
    elif link_style == "telegram_md":
        body = telegram_markdown_text(body)
    else:
        return f"{title}\n{body}"
    quoted = "\n".join(f"> {line}" if line else ">" for line in body.splitlines())
    return f"{title}\n\n{quoted}"


def video_not_sent_notice(
    tweet: TweetItem, *, exclude_videos: bool, video_enabled: bool = True
) -> str:
    if (not exclude_videos and video_enabled) or not any(
        media.path and media.is_video for media in tweet.media
    ):
        return ""
    if exclude_videos:
        return "视频/GIF 附件发送失败，本次已省略。"
    return "视频/GIF 发送已关闭，已跳过下载。"


def is_blank_tweet_body(text: str) -> bool:
    value = str(text or "").strip()
    return value in {"", "(无正文)", "（无正文）"}


def qq_official_markdown_text(text: str) -> str:
    """Escape user-controlled text while preserving allowed plain URLs.

    QQ runs a LaTeX pass *before* Markdown, with KaTeX's default delimiters
    ``\\[..\\]``, ``\\(..\\)``, ``$$..$$`` and ``$..$``.  Escaping a bracket
    or paren therefore builds a formula delimiter out of thin air and the
    text between the markers is swallowed, so those four characters are
    left bare -- verified on a real client.  Link injection still fails
    because ``[label](url)`` needs a literal ``](`` run, which is broken up
    below.

    Only Markdown syntax is escaped.  HTML tags are left as-is: QQ's
    official Markdown subset does not render HTML, so ``<b>`` and friends
    reach the user as literal text rather than markup.  ``<https://...>``
    is the one exception -- QQ auto-links it -- but that only points a URL
    at itself, so it is not an injection vector.
    """

    value = str(text or "")

    def escape_segment(segment: str, *, at_line_start: bool) -> str:
        escaped = segment.replace("\\", "\\\\")
        for char in ("`", "*", "_", "~"):
            escaped = escaped.replace(char, "\\" + char)
        # Brackets and parens cannot carry a backslash (see docstring), so
        # sever the ``](`` seam instead: a zero-width space renders as
        # nothing but stops the link syntax from being recognised.
        escaped = escaped.replace("](", "]" + _ZERO_WIDTH_SPACE + "(")
        # Leading whitespace is preserved but must not shield the marker:
        # QQ's Markdown treats a four-space indent as list nesting, so an
        # indented ``- foo`` in a tweet body still starts a nested list.
        if at_line_start:
            escaped = re.sub(r"^([ \t]*)([>#])", r"\1\\\2", escaped)
            escaped = re.sub(r"^([ \t]*)([-+])(?=\s)", r"\1\\\2", escaped)
            escaped = re.sub(r"^([ \t]*)(\d+)\.(?=\s)", r"\1\2\\.", escaped)
        escaped = re.sub(r"(?<=\n)([ \t]*)([>#])", r"\1\\\2", escaped)
        escaped = re.sub(r"(?<=\n)([ \t]*)([-+])(?=\s)", r"\1\\\2", escaped)
        escaped = re.sub(r"(?<=\n)([ \t]*)(\d+)\.(?=\s)", r"\1\2\\.", escaped)
        return escaped

    pieces: list[str] = []
    last_end = 0
    for match in _QQ_OFFICIAL_URL_RE.finditer(value):
        pieces.append(
            escape_segment(
                value[last_end : match.start()],
                at_line_start=last_end == 0,
            )
        )
        url, trailing = split_url_trailing_punctuation(match.group(0))
        pieces.append(url.replace("(", "%28").replace(")", "%29"))
        if trailing:
            pieces.append(escape_segment(trailing, at_line_start=False))
        last_end = match.end()
    pieces.append(escape_segment(value[last_end:], at_line_start=last_end == 0))
    return "".join(pieces)


def split_url_trailing_punctuation(url: str) -> tuple[str, str]:
    """Split sentence punctuation that the greedy URL match swallowed.

    ``见 (https://example.com)`` must not send ``https://example.com%29``:
    the closing paren belongs to the sentence, not the link.  A paren that
    balances one inside the URL (``/wiki/Foo_(bar)``) is kept.
    """

    end = len(url)
    while end > 0:
        char = url[end - 1]
        if char not in _QQ_OFFICIAL_URL_TRAILING_PUNCTUATION:
            break
        if char == ")" and url.count("(", 0, end) >= url.count(")", 0, end):
            break
        end -= 1
    return url[:end], url[end:]


def qq_official_markdown_link(label: str, url: str) -> str:
    safe_url = str(url or "").strip()
    if safe_url and not safe_url.lower().startswith(("http://", "https://")):
        safe_url = "https://" + safe_url.lstrip("/")
    safe_url = safe_url.replace("(", "%28").replace(")", "%29")
    safe_label = qq_official_markdown_text(label)
    return f"[{safe_label}]({safe_url})"


def telegram_markdown_text(text: str) -> str:
    safe_text = str(text or "")
    for ch in ("\\", "`", "*", "_", "[", "]", "(", ")"):
        safe_text = safe_text.replace(ch, "\\" + ch)
    return safe_text


def telegram_markdown_link(label: str, url: str) -> str:
    safe_label = telegram_markdown_text(label)
    safe_url = str(url or "").strip()
    if safe_url and not safe_url.startswith(("http://", "https://")):
        safe_url = "https://" + safe_url.lstrip("/")
    safe_url = safe_url.replace("(", "%28").replace(")", "%29")
    return "[" + safe_label + "](" + safe_url + ")"


def telegram_tweet_header(
    author_label: str, status_url: str, *, link_label: str = "🔗 查看推文"
) -> str:
    author_name = str(author_label or "").strip().lstrip("@") or "unknown"
    author = f"@{telegram_markdown_text(author_name)}"
    if not status_url:
        return author
    status_link = telegram_markdown_link(link_label, status_url)
    return f"{author} · {status_link}"


def format_video_attachment_text(
    index: int,
    username: str,
    tweet: TweetItem,
    source: str = "",
    media_only: bool = False,
    omit_status_url: bool = True,
    hide_original_when_translated: bool = False,
    link_style: str = "plain",
    *,
    send_batch_summary_enabled: bool = True,
    hide_media_text: bool = False,
) -> str:
    if media_only:
        return "" if hide_media_text else render_source_label(username)
    text = format_tweet(
        index,
        username,
        tweet,
        source=source,
        omit_status_url=omit_status_url,
        hide_original_when_translated=hide_original_when_translated,
        link_style=link_style,
        send_batch_summary_enabled=send_batch_summary_enabled,
    )
    if text:
        return f"{text}\n\n视频/GIF 附件"
    return f"{render_source_label(username)}\n视频/GIF 附件"


def format_header(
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
    send_batch_summary_enabled: bool = True,
) -> str:
    raw_summary = str(batch_summary or "").strip()
    raw_header = str(header_text or "").strip()
    raw_group_label = str(group_label or "").strip()
    is_qq_official_markdown = link_style == "qq_official_md"
    summary = (
        qq_official_markdown_text(raw_summary)
        if is_qq_official_markdown
        else raw_summary
    )
    safe_header = (
        qq_official_markdown_text(raw_header) if is_qq_official_markdown else raw_header
    )
    safe_group_label = (
        qq_official_markdown_text(raw_group_label)
        if is_qq_official_markdown
        else raw_group_label
    )
    lines = []
    if send_batch_summary_enabled:
        if summary:
            lines.append(summary)
        if safe_header:
            lines.append(safe_header)
        if (
            raw_group_label
            and (raw_summary or raw_header)
            and f"分组：{raw_group_label}" not in raw_summary
        ):
            lines.append(f"分组：{safe_group_label}")
    safe_notices = notices
    if is_qq_official_markdown:
        safe_notices = [
            qq_official_markdown_text(str(notice).strip())
            for notice in notices or []
            if str(notice or "").strip()
        ]
    notice_text = "" if media_only else format_notices(safe_notices)
    if notice_text:
        lines.append(notice_text)
    return "\n".join(lines)


def format_notices(notices: list[str] | None = None) -> str:
    clean_notices = [
        notice.strip() for notice in notices or [] if notice and notice.strip()
    ]
    if not clean_notices:
        return ""
    return "\n".join(["⚠️", *[f"- {notice}" for notice in clean_notices]])


def format_media_summary(tweet: TweetItem) -> str:
    image_count = sum(1 for item in tweet.media if item.is_image)
    video_count = sum(1 for item in tweet.media if item.is_video)
    parts = []
    if image_count:
        parts.append(f"图片 {image_count} 张")
    if video_count:
        parts.append(f"视频/GIF {video_count} 个")
    if not parts:
        return ""
    return "📎 " + "，".join(parts)


def format_instance_label(instance: str) -> str:
    parsed = urlparse(instance)
    return parsed.netloc or parsed.path or instance


def format_twitter_trends(trends: list[dict] | None) -> str:
    """Format a list of Twitter/X trending topics into a readable message.

    Defensively uses enumerate(trends, 1) to generate numeric ranks, protecting
    against null or missing rank attributes from the upstream API.
    """
    if not trends:
        return "暂无实时 Twitter/X 热搜趋势，请稍后再试。"

    lines = ["🔥 Twitter/X 实时趋势热搜榜", ""]
    valid_count = 0
    for item in trends:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        valid_count += 1
        context = str(item.get("context") or "").strip()
        if context:
            lines.append(f"{valid_count}. {name} ({context})")
        else:
            lines.append(f"{valid_count}. {name}")

    if valid_count == 0:
        return "暂无实时 Twitter/X 热搜趋势，请稍后再试。"

    lines.append("")
    lines.append("数据来源：FxTwitter / X")
    return "\n".join(lines)

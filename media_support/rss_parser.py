"""RSS 内容解析与过滤，不依赖客户端或网络请求。"""

from __future__ import annotations

import base64
import binascii
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

try:
    from ..shared import (
        TweetItem,
        TweetQuote,
        clean_text,
        normalize_username,
        restore_nitter_links,
    )
    from ..shared.utils import format_tweet_published
    from .status_link import parse_nitter_status_link
except ImportError:
    from media_support.status_link import parse_nitter_status_link
    from shared import (
        TweetItem,
        TweetQuote,
        clean_text,
        normalize_username,
        restore_nitter_links,
    )
    from shared.utils import format_tweet_published


RSS_RESPONSE_LIMIT = 2_000_000


# RSS 视频有时只有缩略图。引用和 Article 封面也可能用相同路径，
# 由 _AuthorMediaDetector 先排除对应的 HTML 容器。
_PROXY_MEDIA_RE = re.compile(r"(?i)/pic/(?:media|[a-z0-9_]+_video_thumb)(?:/|%2f)")
_PBS_MEDIA_RE = re.compile(
    r"(?i)(?:media|amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb)/.+"
)
_ENCODED_PIC_RE = re.compile(r"/pic/enc/([A-Za-z0-9_-]{1,4096}={0,2})$")
_ARTICLE_LINK_RE = re.compile(r"(?i)/i/article/")
_RSS_REPOST_PREFIX_RE = re.compile(r"(?:RT by @[A-Za-z0-9_]+:\s*)+")
_RSS_QUOTE_RE = re.compile(
    r"<blockquote\b[^>]*>\s*<b>[^<]*\(@[A-Za-z0-9_]+\)</b>(?P<body>.*?)"
    r"""<footer\b[^>]*>\s*—\s*<cite>\s*<a\s+href=(?:"(?P<href>[^"]+)"|'(?P<single>[^']+)')"""
    r"[^>]*>[^<]*</a>\s*(?:</cite>\s*)?</footer>\s*</blockquote>\s*$",
    re.DOTALL | re.IGNORECASE,
)


def _split_rss_quote(description: str, instance: str) -> tuple[str, TweetQuote | None]:
    match = _RSS_QUOTE_RE.search(description)
    if match is None:
        return description, None
    status = parse_nitter_status_link(
        unescape(match["href"] or match["single"]), instance
    )
    if status is None:
        return description, None
    quote_html = re.split(
        r"<blockquote\b", match["body"], maxsplit=1, flags=re.IGNORECASE
    )[0]
    quote_text = restore_nitter_links(clean_text(quote_html), instance)
    return description[: match.start()], TweetQuote(
        status.username, quote_text, status.canonical_url
    )


# ElementTree blocks external entities by default but still permits DTD-defined
# entities; reject both declarations before parsing so the plugin needs no new
# runtime dependency just to process untrusted RSS responses.
_UNSAFE_XML_DECLARATION_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


def _is_author_image_src(src: str) -> bool:
    try:
        url = urlsplit(src.strip())
    except ValueError:
        return False
    if url.netloc.lower() == "pbs.twimg.com" and url.scheme in ("https", "http", ""):
        return bool(_PBS_MEDIA_RE.match(url.path.removeprefix("/")))
    if _PROXY_MEDIA_RE.search(url.path):
        return True

    # Shitter/Nitter 的 base64Media 模式会编码原始的相对媒体路径，
    # 包括卡片和头像，因此不能仅根据 /pic/enc/ 前缀判断。
    match = _ENCODED_PIC_RE.search(url.path)
    if not match:
        return False
    encoded = match[1]
    try:
        raw = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        target = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return bool(_PBS_MEDIA_RE.match(target.removeprefix("https://pbs.twimg.com/")))


class _AuthorMediaDetector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_author_media = False
        self._ignored_stack: list[tuple[str, bool]] = []

    @property
    def _inside_ignored_container(self) -> bool:
        return bool(self._ignored_stack and self._ignored_stack[-1][1])

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        ignored = (
            self._inside_ignored_container
            or tag == "blockquote"
            or self._is_ignored_container(attrs)
            or self._is_article_link(tag, attrs)
        )
        if not ignored:
            self._detect_media(tag, attrs)
        if tag in _HTML_VOID_TAGS:
            return
        self._ignored_stack.append((tag, ignored))

    def handle_startendtag(self, tag: str, attrs):
        tag = tag.lower()
        if (
            self._inside_ignored_container
            or tag == "blockquote"
            or self._is_ignored_container(attrs)
            or self._is_article_link(tag, attrs)
        ):
            return
        self._detect_media(tag, attrs)

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in _HTML_VOID_TAGS:
            return
        for index in range(len(self._ignored_stack) - 1, -1, -1):
            if self._ignored_stack[index][0] == tag:
                del self._ignored_stack[index:]
                return

    def _detect_media(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag == "video":
            self.has_author_media = True
            return
        if tag != "img":
            return
        src = self._first_attr_value(attrs, "src")
        if _is_author_image_src(src):
            self.has_author_media = True

    @staticmethod
    def _is_ignored_container(attrs) -> bool:
        class_text = " ".join(_AuthorMediaDetector._attr_values(attrs, "class"))
        classes = {item.lower() for item in class_text.replace("_", "-").split()}
        return any("quote" in item for item in classes)

    @staticmethod
    def _is_article_link(tag: str, attrs) -> bool:
        if tag.lower() != "a":
            return False
        href = _AuthorMediaDetector._first_attr_value(attrs, "href")
        return bool(_ARTICLE_LINK_RE.search(href))

    @staticmethod
    def _first_attr_value(attrs, name: str) -> str:
        return next(iter(_AuthorMediaDetector._attr_values(attrs, name)), "")

    @staticmethod
    def _attr_values(attrs, name: str) -> list[str]:
        normalized_name = name.lower()
        return [
            str(value or "")
            for attr_name, value in attrs
            if str(attr_name or "").lower() == normalized_name
        ]


def _has_author_media(description: str) -> bool:
    if not description:
        return False
    detector = _AuthorMediaDetector()
    detector.feed(description)
    detector.close()
    return detector.has_author_media


def is_repost(tweet: TweetItem, username: str) -> bool:
    return tweet.is_retweet or is_repost_link(tweet.link, username)


def rss_repost_author(username: str, path: str) -> str:
    return "" if path.startswith("i/lists/") else username


def is_repost_link(link: str, username: str) -> bool:
    watched = str(username or "").strip().lstrip("@").lower()
    author = TweetItem(text="", link=link, published="").username
    author = str(author or "").strip().lstrip("@").lower()
    return bool(watched and author and author != watched)


def filter_reposts(
    tweets: list[TweetItem],
    username: str,
    *,
    enabled: bool = True,
) -> tuple[list[TweetItem], int]:
    if not enabled:
        return tweets, 0

    kept: list[TweetItem] = []
    filtered = 0
    for tweet in tweets:
        if is_repost(tweet, username):
            filtered += 1
            continue
        kept.append(tweet)
    return kept, filtered


def tweet_identity(tweet: TweetItem) -> str:
    return tweet.status_id or tweet.link or f"{tweet.published}:{tweet.text}"


def latest_status_id(status_ids: list[str]) -> str:
    # RSS is newest-first; preserve that feed boundary instead of taking
    # the numeric maximum, because repost links can reference an older ID.
    return next(
        (str(status_id) for status_id in status_ids if str(status_id).isdigit()),
        "",
    )


def node_text(node: ET.Element, name: str) -> str:
    child = node.find(name)
    return (child.text or "").strip() if child is not None else ""


def format_pub_date(raw: str) -> str:
    return format_tweet_published(raw)


def normalize_link(link: str, instance: str) -> str:
    if not link:
        return ""
    if link.startswith("/"):
        return f"{instance.rstrip('/')}{link}"
    return link


def parse_rss(
    data: bytes,
    instance: str,
    limit: int,
    skip_plain_text: bool = False,
    username: str = "",
    filter_reposts: bool = True,
    *,
    response_limit: int = RSS_RESPONSE_LIMIT,
) -> tuple[list[TweetItem], int, list[str], int]:
    if len(data) > response_limit:
        raise ValueError(f"RSS 响应超过安全上限 {response_limit} 字节")
    if _UNSAFE_XML_DECLARATION_RE.search(data):
        raise ValueError("RSS XML 包含禁止的 DTD 或实体声明")
    root = ET.fromstring(data)
    channel = root.find("channel") if root.tag.lower().endswith("rss") else root
    if channel is None:
        return [], 0, [], 0
    tweets: list[TweetItem] = []
    scanned_status_ids: list[str] = []
    plain_text_filtered = 0
    items = channel.findall("item")
    for item in items:
        title = node_text(item, "title")
        description = node_text(item, "description")
        link = normalize_link(node_text(item, "link"), instance)
        published = format_pub_date(node_text(item, "pubDate"))
        # Nitter prepends the repost marker to the title, leaving the body intact.
        repost_prefix = _RSS_REPOST_PREFIX_RE.match(title)
        retweeter = ""
        if repost_prefix and (
            not description
            or not " ".join(clean_text(description).split()).startswith(
                " ".join(repost_prefix[0].split())
            )
        ):
            retweeter = repost_prefix[0].partition("@")[2].partition(":")[0]
            title = title[repost_prefix.end() :]
        body, quoted_tweet = _split_rss_quote(description, instance)
        text = clean_text(body if description else title)
        if not text and not link and quoted_tweet is None:
            continue
        watched = normalize_username(username)
        is_retweet = bool(retweeter) or (
            bool(watched) and is_repost_link(link, watched)
        )
        tweet = TweetItem(
            text=restore_nitter_links(text, instance) or "(无正文)",
            link=link,
            published=published,
            is_retweet=is_retweet,
            reposted_by=retweeter or (watched if is_retweet else ""),
            quote=quoted_tweet,
        )
        if filter_reposts and is_repost(tweet, username):
            # Keep the row for the repost counter, but never use it as an anchor.
            tweets.append(tweet)
        else:
            if tweet.status_id:
                scanned_status_ids.append(tweet.status_id)
            # Inspect the raw HTML for author media, including when text is empty.
            if skip_plain_text and not _has_author_media(description):
                plain_text_filtered += 1
                continue
            tweets.append(tweet)
        if limit > 0 and len(tweets) >= limit:
            break
    return tweets, plain_text_filtered, scanned_status_ids, len(items)

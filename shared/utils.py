from __future__ import annotations

import datetime as dt
import hashlib
import html
import re
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    CN_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # pragma: no cover
    CN_TZ = dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")

_DISPLAY_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_NITTER_TITLE_RE = re.compile(
    r"^([A-Za-z]{3} \d{1,2}, \d{4})"
    r"(?:\s*[·•]\s*(\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?))?"
    r"(?:\s*(UTC|GMT|Z))?$",
    re.IGNORECASE,
)

# ──────────────────────────────────────────────────────────────────────
# 数据模型
# ──────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class XdownMediaCandidate:
    kind: str
    url: str
    label: str = ""
    resolution: int | None = None
    duration_seconds: float | None = None
    fallback_url: str = ""
    size_bytes: int | None = None
    bitrate: int | None = None


@dataclass(slots=True)
class TweetMedia:
    kind: str
    url: str
    path: Path | None = None
    duration_seconds: float | None = None
    fallback_url: str = ""

    @property
    def is_image(self) -> bool:
        return self.kind == "image"

    @property
    def is_video(self) -> bool:
        return self.kind in {"video", "dynamic"}


@dataclass(frozen=True, slots=True)
class TweetQuote:
    username: str
    text: str
    url: str
    possibly_sensitive: bool | None = None
    translation: str = ""
    translation_partial: bool = False


@dataclass(slots=True)
class TweetItem:
    text: str
    link: str
    published: str
    media: list[TweetMedia] = field(default_factory=list)
    media_warnings: list[str] = field(default_factory=list)
    ai_warnings: list[str] = field(default_factory=list)
    translation: str = ""
    is_retweet: bool = False
    media_candidates: list[XdownMediaCandidate] = field(default_factory=list)
    possibly_sensitive: bool | None = None
    quote: TweetQuote | None = None
    reposted_by: str = ""
    # None means a legacy body translation may have been cut off before translation.
    translation_partial: bool | None = False

    @property
    def status_id(self) -> str:
        if match := re.search(r"/status(?:es)?/(\d+)", self.link):
            return match.group(1)
        return ""

    @property
    def username(self) -> str:
        path_parts = [part for part in urlparse(self.link).path.split("/") if part]
        if len(path_parts) >= 2 and path_parts[1] in {"status", "statuses"}:
            return path_parts[0].lstrip("@")
        return ""

    @property
    def x_url(self) -> str:
        if self.username and self.status_id:
            return f"https://x.com/{self.username}/status/{self.status_id}"
        return self.link


# No public Nitter instances are shipped.  Users must configure a self-hosted
# instance explicitly; an empty list lets startup diagnostics explain that
# deployment is incomplete instead of silently calling a retired mirror.
DEFAULT_INSTANCES: list[str] = []


def format_tweet_published(raw: str) -> str:
    """Normalize any tweet timestamp to Asia/Shanghai ``YYYY-MM-DD HH:MM:SS``.

    Covers RSS pubDate, Twitter ``created_at``, Fx/Vx strings, and common
    Nitter ``tweet-date`` title values (List/search HTML). Unparseable input
    is returned unchanged.

    Display-form guard: strings already matching ``YYYY-MM-DD HH:MM:SS`` are
    treated as **final Asia/Shanghai wall time** and are not shifted again.
    Callers must not write bare UTC wall clocks in that shape; emit Twitter/
    RFC/ISO forms (with offset) or this function's own output only.

    Date-only Nitter titles (e.g. ``Jul 23, 2026``) are interpreted as
    **UTC midnight**, then converted to Shanghai (typically ``08:00:00``).
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if _DISPLAY_TIME_RE.fullmatch(text):
        # Already normalized (or trusted local display). Do not assume UTC.
        return text

    parsed = _parse_tweet_datetime(text)
    if parsed is None:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _parse_tweet_datetime(text: str) -> dt.datetime | None:
    try:
        parsed = parsedate_to_datetime(text)
        if isinstance(parsed, dt.datetime):
            return parsed
    except (TypeError, ValueError, IndexError, OverflowError):
        pass

    iso = text
    if iso.endswith("Z") and "T" in iso:
        iso = iso[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(iso)
        if isinstance(parsed, dt.datetime):
            return parsed
    except ValueError:
        pass

    # Nitter: "Jul 23, 2026" or "Jul 28, 2026 · 5:15 AM UTC".
    # Times without offset (and date-only) are treated as UTC, then converted
    # by format_tweet_published to Asia/Shanghai.
    m = _NITTER_TITLE_RE.match(text.replace("  ", " ").strip())
    if m:
        date_part = m.group(1)
        time_part = (m.group(2) or "").strip()
        if time_part:
            for fmt in (
                "%b %d, %Y %I:%M %p",
                "%b %d, %Y %I:%M:%S %p",
                "%b %d, %Y %H:%M",
                "%b %d, %Y %H:%M:%S",
            ):
                try:
                    naive = dt.datetime.strptime(  # noqa: DTZ007
                        f"{date_part} {time_part}", fmt
                    )
                    return naive.replace(tzinfo=dt.timezone.utc)
                except ValueError:
                    continue
        try:
            # Date-only → UTC midnight (see format_tweet_published docstring).
            naive = dt.datetime.strptime(date_part, "%b %d, %Y")  # noqa: DTZ007
            return naive.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return None


def format_subscription_count(count: int, group_type: str = "blogger") -> str:
    """Return the user-facing quantity phrase for a subscription group."""
    kind = str(group_type or "blogger").strip().lower()
    if kind == "tag":
        noun = "个搜索订阅"
    elif kind == "list":
        noun = "个 List"
    else:
        noun = "位博主"
    return f"{int(count)} {noun}"


def format_subscription_source(source: str, group_type: str = "blogger") -> str:
    """Render a stored account/query/List key without internal prefixes."""
    raw = str(source or "").strip()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    lowered = raw.lower()
    kind = str(group_type or "blogger").strip().lower()
    if lowered.startswith("q:"):
        kind = "tag"
        raw = raw[2:].strip()
    elif lowered.startswith("list:"):
        kind = "list"
        raw = raw[5:].strip()

    if not raw:
        return "-"
    if kind == "tag":
        return f"搜索「{raw}」"
    if kind == "list":
        return f"List {raw}"
    return f"@{raw}"


_BARE_HOST = (
    r"(?:localhost|(?:\d{1,3}\.){3}\d{1,3}|(?:[a-z0-9-]+\.)+[a-z]{2,})(?::\d+)?"
)
URL_LIKE_RE = re.compile(
    rf"(?i)(?<![@\w])(?:https?://[^\s<>()]+|{_BARE_HOST}(?:/[^\s<>()]*)?)"
)
# Link restoration can keep parentheses inside URLs without changing the
# text stripped from translation prompts.
_RESTORE_URL_CHAR = r"[^\s<>。，！？；：、）】』」”’]"
_RESTORE_URL_RE = re.compile(
    rf"(?i)(?<![@\w])(?:https?://{_RESTORE_URL_CHAR}+|{_BARE_HOST}(?:/{_RESTORE_URL_CHAR}*)?)"
)
_LINK_START = r"(?<![\w@./?=&%:-])"
_LINK_END = r"(?![\w/%-]|\.\w)"
_PIPED_PREFIX = rf"{_LINK_START}(?:https?://)?(?:www\.)?piped\.video/"
_YOUTUBE_VIDEO_ID = r"([A-Za-z0-9_-]{11})"
PIPED_WATCH_RE = re.compile(
    rf"{_PIPED_PREFIX}watch\?v={_YOUTUBE_VIDEO_ID}{_LINK_END}&?", re.IGNORECASE
)
PIPED_SHORT_RE = re.compile(
    rf"{_PIPED_PREFIX}{_YOUTUBE_VIDEO_ID}{_LINK_END}", re.IGNORECASE
)
_DEFAULT_NITTER_HOST_PAT = (
    r"(?:"
    r"localhost|"
    r"127(?:\.\d{1,3}){3}|"
    r"10(?:\.\d{1,3}){3}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|"
    r"192\.168(?:\.\d{1,3}){2}|"
    r"[a-z0-9.-]*nitter[a-z0-9.-]*"
    r")"
)
_DEFAULT_NITTER_HOST_RE = re.compile(rf"^{_DEFAULT_NITTER_HOST_PAT}$", re.IGNORECASE)

NITTER_STATUS_URL_RE = re.compile(
    rf"(?i)(?<![@\w])https?://{_DEFAULT_NITTER_HOST_PAT}(?::\d+)?/([A-Za-z0-9_]{{1,15}})/status(?:es)?/(\d+)(?:#\w+)?"
)
_REGISTERED_NITTER_HOSTS: set[str] = set()


def register_nitter_instances(instances: list[str]) -> None:
    for inst in instances:
        if not inst:
            continue
        try:
            parsed = urlparse(inst if "://" in inst else f"https://{inst}")
            host = (parsed.hostname or "").lower().strip()
            if host:
                _REGISTERED_NITTER_HOSTS.add(host)
        except Exception:
            continue


TRAILING_URL_PUNCT = ".,;:!?)）】』」\"'"


def clamp_int(value, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))


def clamp_float(value, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))


_HTTP_TEXT_ANCHOR_RE = re.compile(
    r"""<a\b[^<>]*?\shref\s*=\s*(?:"(https?://[^"<>\s]+)"|'(https?://[^'<>\s]+)')[^<>]*>([^<>]*)</a\s*>""",
    re.IGNORECASE,
)


def clean_text(raw: str) -> str:
    def expand_url_label(match: re.Match[str]) -> str:
        raw_url = match[1] or match[2]
        url = html.unescape(raw_url)
        display_url = re.sub(r"(?i)^https?://(?:www[0-9]?\.)?", "", url)
        label = html.unescape(match[3]).strip()
        if label in (url, display_url):
            return raw_url
        if label.endswith("…"):
            prefix = label[:-1]
            if prefix and (url.startswith(prefix) or display_url.startswith(prefix)):
                return raw_url
        return match[0]

    # Nitter can shorten the display label while retaining the full URL in href.
    text = _HTTP_TEXT_ANCHOR_RE.sub(expand_url_label, raw or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _restore_piped_links(text: str) -> str:
    def restore_watch(match: re.Match[str]) -> str:
        separator = "?" if match[0].endswith("&") else ""
        return f"https://youtu.be/{match[1]}{separator}"

    text = PIPED_WATCH_RE.sub(restore_watch, text)
    return PIPED_SHORT_RE.sub(r"https://youtu.be/\1", text)


def restore_nitter_links(text: str, instance: str) -> str:
    """Restore known mirror links in text from an HTTP(S) Nitter instance."""
    # Senders also use source labels such as `status-link` and `FxTwitter`.
    instance = instance.strip()
    if not instance.lower().startswith(("http://", "https://")):
        return text
    try:
        host = (urlparse(instance).hostname or "").rstrip(".")
    except ValueError:
        return text
    if not host:
        return text

    if ":" in host:
        host = f"[{host}]"
    mirror_hosts = "|".join(
        re.escape(name) for name in {host, "nitter.net", "localhost"}
    )
    mirror_link = re.compile(
        rf"{_LINK_START}(?:https?://)?(?:{mirror_hosts})\.?(?::[0-9]+)?/"
        r"(?:([a-z0-9_]{1,15})/status(?:es)?/([0-9]+)(?:#m(?!\w))?"
        rf"|t\.co/([a-z0-9]+)){_LINK_END}",
        re.IGNORECASE,
    )

    def restore_mirror(match: re.Match[str]) -> str:
        username, status_id, short_code = match.groups()
        if short_code:
            return f"https://t.co/{short_code}"
        return f"https://x.com/{username}/status/{status_id}"

    return _restore_piped_links(mirror_link.sub(restore_mirror, text))


def normalize_external_links(text: str) -> str:
    text = _restore_piped_links(text or "")
    text = NITTER_STATUS_URL_RE.sub(r"https://x.com/\1/status/\2", text)

    custom_hosts = [
        re.escape(h)
        for h in _REGISTERED_NITTER_HOSTS
        if h and not _DEFAULT_NITTER_HOST_RE.match(h)
    ]
    if custom_hosts:
        custom_re = re.compile(
            r"(?i)(?<![@\w])https?://(?:"
            + "|".join(custom_hosts)
            + r")(?::\d+)?/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)(?:#\w+)?"
        )
        text = custom_re.sub(r"https://x.com/\1/status/\2", text)
    return text


def _trim_restored_url(link: str) -> str:
    depth = 0
    opening = 0
    for i, char in enumerate(link):
        if char == "(":
            if not depth:
                opening = i
            depth += 1
        elif char == ")":
            if not depth:
                link = link[:i]
                break
            depth -= 1
    if depth:
        link = link[:opening]
    return link.rstrip(TRAILING_URL_PUNCT.replace(")", "") + "]}")


def extract_external_links(text: str) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()
    for match in _RESTORE_URL_RE.finditer(normalize_external_links(text or "")):
        link = _trim_restored_url(match.group(0))
        if not link.startswith(("http://", "https://")):
            link = f"https://{link}"
        if link not in seen:
            links.append(link)
            seen.add(link)
    return links


def strip_external_links(text: str) -> str:
    normalized = normalize_external_links(text or "")
    orig_lines = normalized.splitlines()
    cleaned: list[str] = []
    for orig in orig_lines:
        line = re.sub(r"[ \t]+", " ", URL_LIKE_RE.sub("", orig)).strip()
        if line:
            if re.fullmatch(r"^[—–―]+\s*$", line) and URL_LIKE_RE.search(orig):
                continue
            cleaned.append(line)
        elif not line and cleaned and cleaned[-1]:
            cleaned.append(line)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned).strip()


def file_uri(path: Path) -> str:
    if not path.is_absolute():
        path = path.resolve()
    posix_path = path.as_posix()
    if posix_path.startswith("/"):
        return f"file:///{posix_path.lstrip('/')}"
    return path.as_uri()


def generate_file_name(url: str, default_suffix: str = "") -> str:
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix
    # Percent-encoded junk can trail the real extension (e.g. nitter's
    # /video/<code>/https%3A...mp4%3Ftag%3D29 proxy URLs). The naive suffix
    # there is ".mp4%3Ftag%3D29", and a later URI decode turns it into a '?'
    # that no longer matches the file on disk. Only accept plain extensions.
    if suffix and not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix):
        suffix = ""
    if not suffix:
        query = parse_qs(parsed.query)
        media_format = (query.get("format") or [""])[0].strip(".")
        suffix = f".{media_format}" if media_format else default_suffix
        if suffix and not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix):
            suffix = default_suffix
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    return f"{digest}{suffix or default_suffix}"


def load_instances(value) -> list[str]:
    if isinstance(value, str):
        raw_items = re.split(r"[\n,]+", value)
    elif isinstance(value, list):
        raw_items = [str(item) for item in value]
    else:
        raw_items = DEFAULT_INSTANCES

    instances: list[str] = []
    for item in raw_items:
        item = item.strip().rstrip("/")
        if not item:
            continue
        if not item.startswith(("http://", "https://")):
            item = f"https://{item}"
        if item not in instances:
            instances.append(item)
    register_nitter_instances(instances)
    return instances or DEFAULT_INSTANCES


def normalize_username(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        path = urlparse(value).path.strip("/")
        value = path.split("/", 1)[0] if path else ""
    value = value.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", value):
        return ""
    return value


def normalize_seen_account_key(value: str) -> str:
    """Normalize username, tag-query, and Twitter List seen/scan keys."""
    value = (value or "").strip()
    if not value:
        return ""
    if value[:2].casefold() == "q:":
        body = value[2:].strip()
        folded = body.casefold()
        if not body or len(body) > 200 or len(folded) > 200:
            return ""
        return "q:" + folded
    if value[:5].casefold() == "list:":
        list_id = value[5:].strip()
        if not list_id.isdigit() or len(list_id) > 20 or int(list_id) <= 0:
            return ""
        return "list:" + list_id
    return normalize_username(value)


def safe_call(obj, method_name: str):
    method = getattr(obj, method_name, None)
    if not callable(method):
        return None
    try:
        return method()
    except Exception:
        return None


def node_uin(event):
    for method_name in ("get_self_id", "get_sender_id"):
        value = safe_call(event, method_name)
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                return value
    return 10000

"""No-login Twitter / X URL extraction, FxTwitter/VxTwitter fetching, and formatting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import html
import re
from typing import Any, Iterable, Literal, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .media_downloader import (
    API_ALLOWED_HOSTS,
    MediaDownloadError,
    TwitterMediaDownloader,
)


ALLOWED_TWEET_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "fxtwitter.com",
        "www.fxtwitter.com",
        "fixupx.com",
        "www.fixupx.com",
        "vxtwitter.com",
        "www.vxtwitter.com",
        "fixvx.com",
        "www.fixvx.com",
    }
)

_TWEET_LINK_RE = re.compile(
    r"(?:https?://)?(?:(?:www|mobile)\.)?"
    r"(?:x\.com|twitter\.com|fxtwitter\.com|fixupx\.com|vxtwitter\.com|fixvx\.com)"
    r"/(?:i/web|[A-Za-z0-9_]{1,32})/status/\d+[^\s<>\"'\]\)）}，。！？、]*",
    re.IGNORECASE,
)

_STATUS_PATH_RE = re.compile(
    r"^/(?:(?P<web>i/web)|(?P<user>[A-Za-z0-9_]{1,32}))/status/(?P<tweet_id>\d+)"
    r"(?:/(?:photo|video)/\d+)?/?$",
    re.IGNORECASE,
)

_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'，。；：！？）】》」』"
_TRAILING_TCO_RE = re.compile(r"(?:\s+https?://t\.co/[A-Za-z0-9]+)+\s*$")


class TwitterApiError(RuntimeError):
    """Raised when a tweet URL is invalid or cannot be fetched."""


@dataclass(frozen=True)
class TweetRef:
    screen_name: str
    tweet_id: str
    canonical_url: str


@dataclass(frozen=True)
class TweetMedia:
    kind: Literal["photo", "video", "gif"]
    url: str
    thumbnail_url: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    alt_text: str = ""
    from_quote: bool = False


@dataclass(frozen=True)
class TweetData:
    tweet_id: str
    url: str
    author_name: str
    author_screen_name: str
    created_at: str
    text: str
    photos: tuple[TweetMedia, ...] = ()
    videos: tuple[TweetMedia, ...] = ()
    possibly_sensitive: bool = False
    quote: TweetData | None = None
    provider: str = "fxtwitter"


def parse_tweet_url(raw_url: str) -> TweetRef:
    """Validate and normalize a Twitter/X status URL to a canonical TweetRef."""
    value = html.unescape(str(raw_url or "")).strip().strip("<>")
    value = value.rstrip(_TRAILING_PUNCTUATION)
    if not value:
        raise TwitterApiError("请提供有效的推特 / X 链接。")
    if "://" not in value:
        value = f"https://{value}"

    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if scheme not in {"http", "https"} or host not in ALLOWED_TWEET_HOSTS:
        raise TwitterApiError("仅支持 x.com / twitter.com 及其常见镜像站的推文链接。")
    if parsed.username or parsed.password or parsed.port:
        raise TwitterApiError("推文链接不能包含账号密码或自定义端口。")

    match = _STATUS_PATH_RE.fullmatch(parsed.path)
    if not match:
        raise TwitterApiError("未识别到有效的推文状态链接（缺少 /status/推文ID）。")

    tweet_id = match.group("tweet_id")
    raw_user = match.group("user") or "i"
    screen_name = raw_user if raw_user.lower() != "web" else "i"
    canonical_url = f"https://x.com/{screen_name}/status/{tweet_id}"
    return TweetRef(
        screen_name=screen_name,
        tweet_id=tweet_id,
        canonical_url=canonical_url,
    )


def _walk_string_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield html.unescape(value)
    elif isinstance(value, dict):
        for child in value.values():
            yield from _walk_string_values(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk_string_values(child)


def extract_tweet_refs(*sources: Any) -> list[TweetRef]:
    """Extract unique TweetRefs from message text or QQ JSON card payloads."""
    refs: list[TweetRef] = []
    seen_ids: set[str] = set()
    for source in sources:
        for text in _walk_string_values(source):
            for match in _TWEET_LINK_RE.finditer(text):
                candidate = match.group(0).rstrip(_TRAILING_PUNCTUATION)
                try:
                    ref = parse_tweet_url(candidate)
                except TwitterApiError:
                    continue
                if ref.tweet_id in seen_ids:
                    continue
                seen_ids.add(ref.tweet_id)
                refs.append(ref)
    return refs


def _upgrade_photo_url(raw_url: str) -> str:
    """Request original resolution for pbs.twimg.com/media URLs when possible."""
    url = str(raw_url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https" or host != "pbs.twimg.com":
        return url
    if not parts.path.startswith("/media/"):
        return url

    query_pairs = dict(parse_qsl(parts.query, keep_blank_values=True))
    query_pairs["name"] = "orig"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), ""))


def _is_mp4_url(url: str) -> bool:
    path = urlsplit(str(url or "")).path.lower()
    return path.endswith(".mp4")


def _select_fx_video_url(item: dict[str, Any]) -> str:
    variants = item.get("variants")
    best_url = ""
    best_bitrate = -1
    if isinstance(variants, list):
        for variant in variants:
            if not isinstance(variant, dict):
                continue
            url = str(variant.get("url") or "").strip()
            content_type = str(variant.get("content_type") or "").lower()
            if not url:
                continue
            if "mp4" not in content_type and not _is_mp4_url(url):
                continue
            try:
                bitrate = int(variant.get("bitrate") or 0)
            except (TypeError, ValueError):
                bitrate = 0
            if bitrate >= best_bitrate:
                best_bitrate = bitrate
                best_url = url
    if best_url:
        return best_url
    direct = str(item.get("url") or "").strip()
    return direct


def _clean_tweet_text(text: str, *, has_media: bool) -> str:
    cleaned = html.unescape(str(text or "")).replace("\r\n", "\n").strip()
    if has_media:
        cleaned = _TRAILING_TCO_RE.sub("", cleaned).strip()
    return cleaned


def _format_timestamp(raw_created_at: str, timestamp: Any) -> str:
    try:
        epoch = int(timestamp)
    except (TypeError, ValueError):
        epoch = 0
    if epoch > 0:
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    return str(raw_created_at or "").strip()


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _parse_fxtwitter_tweet(
    payload: dict[str, Any],
    *,
    fallback_ref: TweetRef | None = None,
    from_quote: bool = False,
    allow_quote: bool = True,
) -> TweetData:
    author = payload.get("author")
    if not isinstance(author, dict):
        author = {}

    tweet_id = str(payload.get("id") or (fallback_ref.tweet_id if fallback_ref else "")).strip()
    screen_name = str(
        author.get("screen_name")
        or (fallback_ref.screen_name if fallback_ref else "i")
    ).strip() or "i"
    author_name = str(author.get("name") or screen_name).strip()
    canonical_url = (
        f"https://x.com/{screen_name}/status/{tweet_id}"
        if tweet_id
        else str(payload.get("url") or (fallback_ref.canonical_url if fallback_ref else "")).strip()
    )

    photos: list[TweetMedia] = []
    videos: list[TweetMedia] = []
    media = payload.get("media")
    if isinstance(media, dict):
        seen_photo_urls: set[str] = set()
        seen_video_urls: set[str] = set()
        for item in media.get("photos") or ():
            if not isinstance(item, dict):
                continue
            photo_url = _upgrade_photo_url(str(item.get("url") or ""))
            if not photo_url or photo_url in seen_photo_urls:
                continue
            seen_photo_urls.add(photo_url)
            photos.append(
                TweetMedia(
                    kind="photo",
                    url=photo_url,
                    thumbnail_url=photo_url,
                    width=_as_int(item.get("width")),
                    height=_as_int(item.get("height")),
                    alt_text=str(item.get("altText") or "").strip(),
                    from_quote=from_quote,
                )
            )
        for item in media.get("videos") or ():
            if not isinstance(item, dict):
                continue
            video_url = _select_fx_video_url(item)
            thumb_url = str(item.get("thumbnail_url") or "").strip()
            if not video_url and not thumb_url:
                continue
            dedupe_key = video_url or thumb_url
            if dedupe_key in seen_video_urls:
                continue
            seen_video_urls.add(dedupe_key)
            raw_type = str(item.get("type") or "").strip().lower()
            kind: Literal["video", "gif"] = (
                "gif" if raw_type in {"gif", "animated_gif"} else "video"
            )
            videos.append(
                TweetMedia(
                    kind=kind,
                    url=video_url,
                    thumbnail_url=thumb_url,
                    width=_as_int(item.get("width")),
                    height=_as_int(item.get("height")),
                    duration=_as_float(item.get("duration")),
                    from_quote=from_quote,
                )
            )
        for item in media.get("all") or ():
            if not isinstance(item, dict):
                continue
            raw_type = str(item.get("type") or "").strip().lower()
            if raw_type in {"photo", "image"}:
                photo_url = _upgrade_photo_url(str(item.get("url") or ""))
                if not photo_url or photo_url in seen_photo_urls:
                    continue
                seen_photo_urls.add(photo_url)
                photos.append(
                    TweetMedia(
                        kind="photo",
                        url=photo_url,
                        thumbnail_url=photo_url,
                        width=_as_int(item.get("width")),
                        height=_as_int(item.get("height")),
                        alt_text=str(item.get("altText") or "").strip(),
                        from_quote=from_quote,
                    )
                )
            elif raw_type in {"video", "gif", "animated_gif"}:
                video_url = _select_fx_video_url(item)
                thumb_url = str(item.get("thumbnail_url") or "").strip()
                if not video_url and not thumb_url:
                    continue
                dedupe_key = video_url or thumb_url
                if dedupe_key in seen_video_urls or dedupe_key in seen_photo_urls:
                    continue
                seen_video_urls.add(dedupe_key)
                kind = "gif" if raw_type in {"gif", "animated_gif"} else "video"
                videos.append(
                    TweetMedia(
                        kind=kind,
                        url=video_url,
                        thumbnail_url=thumb_url,
                        width=_as_int(item.get("width")),
                        height=_as_int(item.get("height")),
                        duration=_as_float(item.get("duration")),
                        from_quote=from_quote,
                    )
                )

    raw_text = str(payload.get("text") or "")
    raw_text_obj = payload.get("raw_text")
    if not raw_text and isinstance(raw_text_obj, dict):
        raw_text = str(raw_text_obj.get("text") or "")

    text = _clean_tweet_text(raw_text, has_media=bool(photos or videos))
    created_at = _format_timestamp(
        str(payload.get("created_at") or ""),
        payload.get("created_timestamp"),
    )

    quote_data: TweetData | None = None
    raw_quote = payload.get("quote")
    if allow_quote and isinstance(raw_quote, dict):
        quote_data = _parse_fxtwitter_tweet(
            raw_quote,
            from_quote=True,
            allow_quote=False,
        )

    return TweetData(
        tweet_id=tweet_id,
        url=canonical_url,
        author_name=author_name,
        author_screen_name=screen_name,
        created_at=created_at,
        text=text,
        photos=tuple(photos),
        videos=tuple(videos),
        possibly_sensitive=bool(payload.get("possibly_sensitive", False)),
        quote=quote_data,
        provider="fxtwitter",
    )


def _parse_vxtwitter_tweet(
    payload: dict[str, Any],
    *,
    fallback_ref: TweetRef | None = None,
    from_quote: bool = False,
    allow_quote: bool = True,
) -> TweetData:
    tweet_id = str(
        payload.get("tweetID") or (fallback_ref.tweet_id if fallback_ref else "")
    ).strip()
    screen_name = str(
        payload.get("user_screen_name")
        or (fallback_ref.screen_name if fallback_ref else "i")
    ).strip() or "i"
    author_name = str(payload.get("user_name") or screen_name).strip()
    canonical_url = (
        f"https://x.com/{screen_name}/status/{tweet_id}"
        if tweet_id
        else str(payload.get("tweetURL") or (fallback_ref.canonical_url if fallback_ref else "")).strip()
    )

    photos: list[TweetMedia] = []
    videos: list[TweetMedia] = []
    media_items = payload.get("media_extended")
    if isinstance(media_items, list) and media_items:
        for item in media_items:
            if not isinstance(item, dict):
                continue
            media_type = str(item.get("type") or "").strip().lower()
            size = item.get("size") if isinstance(item.get("size"), dict) else {}
            width = _as_int(size.get("width"))
            height = _as_int(size.get("height"))
            media_url = str(item.get("url") or "").strip()
            thumb_url = str(item.get("thumbnail_url") or "").strip()
            if media_type in {"image", "photo"}:
                upgraded = _upgrade_photo_url(media_url)
                if not upgraded:
                    continue
                photos.append(
                    TweetMedia(
                        kind="photo",
                        url=upgraded,
                        thumbnail_url=thumb_url or upgraded,
                        width=width,
                        height=height,
                        alt_text=str(item.get("altText") or "").strip(),
                        from_quote=from_quote,
                    )
                )
            elif media_type in {"video", "gif", "animated_gif"}:
                if not media_url and not thumb_url:
                    continue
                kind: Literal["video", "gif"] = (
                    "gif" if media_type in {"gif", "animated_gif"} else "video"
                )
                videos.append(
                    TweetMedia(
                        kind=kind,
                        url=media_url,
                        thumbnail_url=thumb_url,
                        width=width,
                        height=height,
                        duration=_as_float(item.get("duration_millis")) / 1000.0,
                        from_quote=from_quote,
                    )
                )
    elif isinstance(payload.get("mediaURLs"), list):
        for raw_url in payload.get("mediaURLs") or ():
            media_url = str(raw_url or "").strip()
            if not media_url:
                continue
            if _is_mp4_url(media_url):
                kind = "gif" if "/tweet_video/" in urlsplit(media_url).path.lower() else "video"
                videos.append(TweetMedia(kind=kind, url=media_url, from_quote=from_quote))
            else:
                upgraded = _upgrade_photo_url(media_url)
                photos.append(
                    TweetMedia(
                        kind="photo",
                        url=upgraded,
                        thumbnail_url=upgraded,
                        from_quote=from_quote,
                    )
                )

    text = _clean_tweet_text(
        str(payload.get("text") or ""),
        has_media=bool(photos or videos),
    )
    created_at = _format_timestamp(
        str(payload.get("date") or ""),
        payload.get("date_epoch"),
    )

    quote_data: TweetData | None = None
    raw_qrt = payload.get("qrt")
    if allow_quote and isinstance(raw_qrt, dict):
        quote_data = _parse_vxtwitter_tweet(
            raw_qrt,
            from_quote=True,
            allow_quote=False,
        )

    return TweetData(
        tweet_id=tweet_id,
        url=canonical_url,
        author_name=author_name,
        author_screen_name=screen_name,
        created_at=created_at,
        text=text,
        photos=tuple(photos),
        videos=tuple(videos),
        possibly_sensitive=bool(payload.get("possibly_sensitive", False)),
        quote=quote_data,
        provider="vxtwitter",
    )


async def fetch_tweet(
    ref_or_url: TweetRef | str,
    *,
    downloader: TwitterMediaDownloader,
    include_quote: bool = True,
) -> TweetData:
    """Fetch a tweet without login using FxTwitter first and VxTwitter as fallback."""
    ref = ref_or_url if isinstance(ref_or_url, TweetRef) else parse_tweet_url(ref_or_url)
    errors: list[str] = []

    fx_url = f"https://api.fxtwitter.com/{ref.screen_name}/status/{ref.tweet_id}"
    try:
        fx_payload = await downloader.fetch_json(fx_url, allowed_hosts=API_ALLOWED_HOSTS)
        code = _as_int(fx_payload.get("code"))
        tweet_obj = fx_payload.get("tweet")
        if code == 200 and isinstance(tweet_obj, dict):
            return _parse_fxtwitter_tweet(
                tweet_obj,
                fallback_ref=ref,
                allow_quote=include_quote,
            )
        if code == 404:
            errors.append("FxTwitter: 推文不存在或已删除")
        elif code in {401, 403}:
            errors.append("FxTwitter: 推文受保护或需要登录查看")
        else:
            msg = str(fx_payload.get("message") or f"code={code or 'unknown'}")
            errors.append(f"FxTwitter: {msg}")
    except MediaDownloadError as exc:
        errors.append(f"FxTwitter: {exc}")

    vx_url = f"https://api.vxtwitter.com/{ref.screen_name}/status/{ref.tweet_id}"
    try:
        vx_payload = await downloader.fetch_json(vx_url, allowed_hosts=API_ALLOWED_HOSTS)
        if vx_payload.get("tweetID") or vx_payload.get("text") or vx_payload.get("media_extended"):
            return _parse_vxtwitter_tweet(
                vx_payload,
                fallback_ref=ref,
                allow_quote=include_quote,
            )
        errors.append("VxTwitter: 未返回有效推文内容")
    except MediaDownloadError as exc:
        errors.append(f"VxTwitter: {exc}")

    raise TwitterApiError("获取推文失败：" + "；".join(errors))


def format_tweet_text(
    tweet: TweetData,
    *,
    include_quote: bool = True,
    notes: Sequence[str] = (),
) -> str:
    """Format tweet metadata, body text, optional quote tweet, and notes."""
    header = f"{tweet.author_name} (@{tweet.author_screen_name})"
    if tweet.created_at:
        header = f"{header} · {tweet.created_at}"

    sections: list[str] = [header]
    if tweet.text:
        sections.append(tweet.text)

    if include_quote and tweet.quote is not None:
        quote = tweet.quote
        quote_header = f"引用 {quote.author_name} (@{quote.author_screen_name})"
        if quote.created_at:
            quote_header = f"{quote_header} · {quote.created_at}"
        quote_lines = [f"--- {quote_header} ---"]
        if quote.text:
            quote_lines.append(quote.text)
        elif quote.photos or quote.videos:
            quote_lines.append("[引用推文包含媒体]")
        sections.append("\n".join(quote_lines))

    for note in notes:
        clean_note = str(note or "").strip()
        if clean_note:
            sections.append(f"提示：{clean_note}")

    return "\n\n".join(sections)

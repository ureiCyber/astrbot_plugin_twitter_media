from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import getproxies
import uuid

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
import astrbot.api.message_components as Comp
from astrbot.api.star import Context, Star

from .image_safety import normalize_image_for_qq, validate_qq_image
from .media_downloader import (
    IMAGE_ALLOWED_HOSTS,
    VIDEO_ALLOWED_HOSTS,
    MediaDownloadError,
    MediaTooLargeError,
    ProxyConfigError,
    TwitterMediaDownloader,
)
from .twitter_api import (
    TweetData,
    TweetMedia,
    TweetRef,
    TwitterApiError,
    extract_tweet_refs,
    fetch_tweet,
    format_tweet_text,
    parse_tweet_url,
)


_COMMAND_PREFIX_RE = re.compile(r"^\s*[/!！#]?(?:tw|twitter|x)(?:\s|$)", re.IGNORECASE)
_TEMP_VIDEO_TTL_SECONDS = 600.0


class TwitterMediaPlugin(Star):
    """AstrBot plugin: forward Twitter/X text, images, and videos without login."""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        concurrency = self._bounded_int("max_concurrency", 2, 1, 4)
        self._slots = asyncio.Semaphore(concurrency)
        self._recent_tweets: dict[tuple[str, str], float] = {}
        self._owned_video_paths: dict[str, float] = {}

    def _bounded_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _proxy_enabled(self) -> bool:
        return bool(self.config.get("proxy_enabled", True))

    def _astrbot_global_proxy(self) -> str:
        get_config = getattr(self.context, "get_config", None)
        if not callable(get_config):
            return ""
        try:
            global_cfg = get_config()
        except Exception:
            return ""
        if not isinstance(global_cfg, dict):
            return ""
        return str(global_cfg.get("http_proxy", "") or "").strip()

    @staticmethod
    def _env_or_system_proxy() -> tuple[str, str]:
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            value = str(os.environ.get(key, "") or "").strip()
            if value:
                return value, "env"
        try:
            system_proxies = getproxies()
        except Exception:
            system_proxies = {}
        for key in ("https", "http"):
            value = str(system_proxies.get(key, "") or "").strip()
            if value:
                return value, "system"
        return "", "direct"

    def _resolve_proxy(self) -> tuple[str, str]:
        """Resolve effective proxy URL and source label ('plugin'|'astrbot'|'env'|'system'|'direct')."""
        if not self._proxy_enabled():
            return "", "disabled"

        plugin_proxy = str(self.config.get("proxy_url", "") or "").strip()
        if plugin_proxy:
            return plugin_proxy, "plugin"

        astrbot_proxy = self._astrbot_global_proxy()
        if astrbot_proxy:
            return astrbot_proxy, "astrbot"

        return self._env_or_system_proxy()

    def _video_temp_dir(self) -> Path:
        return Path(tempfile.gettempdir()) / "astrbot_plugin_twitter_media"

    def _prune_expired_videos(self, *, force_all: bool = False) -> None:
        now = time.monotonic()
        expired = [
            path
            for path, created_at in self._owned_video_paths.items()
            if force_all or (now - created_at >= _TEMP_VIDEO_TTL_SECONDS)
        ]
        for path in expired:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                continue
            self._owned_video_paths.pop(path, None)

    def _max_video_mb(self) -> int:
        return self._bounded_int("max_video_mb", 50, 1, 200)

    def _create_downloader(self) -> TwitterMediaDownloader:
        proxy_url, proxy_source = self._resolve_proxy()
        max_video_bytes = self._max_video_mb() * 1024 * 1024
        if proxy_url and proxy_source != "plugin":
            # Gracefully ignore unsupported auto-detected proxy schemes (e.g. socks5)
            # instead of failing the request; explicit plugin proxy_url stays strict.
            try:
                downloader = TwitterMediaDownloader(
                    proxy_url=proxy_url,
                    request_timeout_seconds=self._bounded_int(
                        "request_timeout_seconds", 25, 5, 120
                    ),
                    video_timeout_seconds=self._bounded_int(
                        "video_download_timeout_seconds", 60, 10, 300
                    ),
                    max_video_bytes=max_video_bytes,
                )
            except ProxyConfigError as exc:
                logger.warning(
                    f"自动读取到的代理（来源={proxy_source}）不受支持，已回退直连：{exc}"
                )
                proxy_url = ""
                proxy_source = "direct"
            else:
                logger.info(f"推特请求使用代理：source={proxy_source}")
                return downloader

        if proxy_url:
            logger.info(f"推特请求使用代理：source={proxy_source}")
        else:
            logger.info(f"推特请求未使用代理：source={proxy_source}")
        return TwitterMediaDownloader(
            proxy_url=proxy_url,
            request_timeout_seconds=self._bounded_int(
                "request_timeout_seconds", 25, 5, 120
            ),
            video_timeout_seconds=self._bounded_int(
                "video_download_timeout_seconds", 60, 10, 300
            ),
            max_video_bytes=max_video_bytes,
        )

    @staticmethod
    def _message_payloads(event: AstrMessageEvent) -> list[object]:
        """Extract nested message component payloads (e.g. QQ JSON share cards)."""
        message_obj = getattr(event, "message_obj", None)
        payloads: list[object] = []
        for component in list(getattr(message_obj, "message", None) or []):
            data = getattr(component, "data", None)
            if data is not None:
                payloads.append(data)
        raw_message = getattr(message_obj, "raw_message", None)
        if raw_message is not None:
            payloads.append(raw_message)
        return payloads

    def _is_recent_group_tweet(self, group_id: str, tweet_id: str) -> bool:
        ttl = self._bounded_int("dedupe_seconds", 60, 0, 3600)
        if ttl == 0:
            return False

        now = time.monotonic()
        expired = [
            key for key, ts in self._recent_tweets.items() if now - ts >= ttl
        ]
        for key in expired:
            self._recent_tweets.pop(key, None)

        key = (group_id, tweet_id)
        if key in self._recent_tweets:
            return True
        self._recent_tweets[key] = now
        return False

    @staticmethod
    def _with_reply(event: AstrMessageEvent, chain: list[object]) -> list[object]:
        message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        reply_cls = getattr(Comp, "Reply", None)
        if (
            reply_cls is not None
            and isinstance(message_id, (str, int))
            and not isinstance(message_id, bool)
            and str(message_id).strip()
        ):
            return [reply_cls(id=str(message_id).strip()), *chain]
        return list(chain)

    def _multi_image_mode(self) -> str:
        mode = str(self.config.get("multi_image_mode", "direct") or "direct").strip().lower()
        return mode if mode in {"direct", "forward"} else "direct"

    def _forward_sender_identity(
        self, event: AstrMessageEvent, tweet: TweetData
    ) -> tuple[str, str]:
        raw_uin = str(self.config.get("forward_sender_uin", "") or "").strip()
        if not raw_uin:
            get_self_id = getattr(event, "get_self_id", None)
            if callable(get_self_id):
                try:
                    raw_uin = str(get_self_id() or "").strip()
                except Exception:
                    raw_uin = ""
        if not raw_uin:
            raw_uin = str(
                getattr(getattr(event, "message_obj", None), "self_id", "") or ""
            ).strip()
        if not raw_uin:
            raw_uin = "10000"

        raw_name = str(self.config.get("forward_sender_name", "") or "").strip()
        if raw_name:
            name = raw_name
        else:
            name = f"{tweet.author_name} (@{tweet.author_screen_name})"
        return raw_uin, name

    def _build_direct_chain(
        self,
        event: AstrMessageEvent,
        text: str,
        images: list[bytes],
    ) -> list[object]:
        """Build a standard reply message with tweet text and all images."""
        components: list[object] = [Comp.Plain(text)]
        components.extend(Comp.Image.fromBytes(data) for data in images)
        return self._with_reply(event, components)

    def _build_forward_chain(
        self,
        event: AstrMessageEvent,
        tweet: TweetData,
        text: str,
        images: list[bytes],
    ) -> list[object]:
        """Build a merged forward message with 1 text node + 1 node per image."""
        uin, name = self._forward_sender_identity(event, tweet)
        node_cls = getattr(Comp, "Node", None)
        if node_cls is None:
            # Fallback for environments without forward Node support.
            return self._build_direct_chain(event, text, images)

        nodes = [node_cls(uin=uin, name=name, content=[Comp.Plain(text)])]
        for data in images:
            nodes.append(
                node_cls(uin=uin, name=name, content=[Comp.Image.fromBytes(data)])
            )

        nodes_cls = getattr(Comp, "Nodes", None)
        if nodes_cls is not None:
            return [nodes_cls(nodes=nodes)]
        return nodes

    async def _download_and_normalize_photo(
        self,
        downloader: TwitterMediaDownloader,
        photo: TweetMedia,
    ) -> bytes:
        candidates = [photo.url]
        if photo.thumbnail_url and photo.thumbnail_url not in candidates:
            candidates.append(photo.thumbnail_url)

        last_error: Exception | None = None
        for candidate_url in candidates:
            try:
                raw_bytes = await downloader.download_image(candidate_url)
                return await asyncio.to_thread(normalize_image_for_qq, raw_bytes)
            except Exception as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    @staticmethod
    def _is_gif_image_url(url: str) -> bool:
        return urlsplit(str(url or "")).path.lower().endswith(".gif")

    async def _convert_gif_mp4_to_gif(self, mp4_path: Path) -> bytes | None:
        """Convert a Twitter tweet_video MP4 to a QQ-safe animated GIF when ffmpeg exists."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None

        gif_path = mp4_path.parent / f"tw-gif-{uuid.uuid4().hex}.gif"
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(mp4_path),
                "-vf",
                "fps=15,scale='min(480,iw)':-1:flags=lanczos,split[s0][s1];"
                "[s0]palettegen=max_colors=128:stats_mode=diff[p];"
                "[s1][p]paletteuse=dither=bayer:bayer_scale=3",
                "-loop",
                "0",
                str(gif_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=20.0)
            if proc.returncode != 0 or not gif_path.exists():
                return None
            gif_bytes = await asyncio.to_thread(gif_path.read_bytes)
            await asyncio.to_thread(validate_qq_image, gif_bytes)
            return gif_bytes
        except Exception:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return None
        finally:
            try:
                gif_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _download_thumbnail_fallback(
        self,
        downloader: TwitterMediaDownloader,
        video: TweetMedia,
    ) -> bytes | None:
        if not video.thumbnail_url:
            return None
        try:
            raw_bytes = await downloader.download_image(video.thumbnail_url)
            return await asyncio.to_thread(normalize_image_for_qq, raw_bytes)
        except Exception:
            logger.warning("下载推特视频封面图失败。", exc_info=True)
            return None

    async def _prepare_tweet_chains(
        self, event: AstrMessageEvent, ref: TweetRef
    ) -> list[list[object]]:
        """Fetch tweet + media and return ordered outbound message chains."""
        self._prune_expired_videos()
        include_quote = bool(self.config.get("include_quote_tweet", True))
        allow_nsfw = bool(self.config.get("allow_nsfw", False))
        send_video_enabled = bool(self.config.get("send_video_enabled", True))

        async with self._slots:
            async with self._create_downloader() as downloader:
                tweet = await fetch_tweet(
                    ref,
                    downloader=downloader,
                    include_quote=include_quote,
                )

                is_sensitive = tweet.possibly_sensitive or (
                    include_quote
                    and tweet.quote is not None
                    and tweet.quote.possibly_sensitive
                )
                if is_sensitive and not allow_nsfw:
                    text = format_tweet_text(
                        tweet,
                        include_quote=include_quote,
                        notes=("该推文被标记为敏感内容（NSFW），已按配置隐藏媒体。",),
                    )
                    return [self._with_reply(event, [Comp.Plain(text)])]

                photos = list(tweet.photos)
                videos = list(tweet.videos)
                if include_quote and tweet.quote is not None:
                    photos.extend(tweet.quote.photos)
                    videos.extend(tweet.quote.videos)

                notes: list[str] = []
                image_bytes_list: list[bytes] = []

                if photos:
                    photo_results = await asyncio.gather(
                        *(
                            self._download_and_normalize_photo(downloader, photo)
                            for photo in photos
                        ),
                        return_exceptions=True,
                    )
                    failed_photos = 0
                    for item in photo_results:
                        if isinstance(item, BaseException):
                            failed_photos += 1
                            logger.warning(f"推特图片下载或转码失败：{item}")
                        else:
                            image_bytes_list.append(item)
                    if failed_photos:
                        notes.append(f"有 {failed_photos} 张图片下载失败。")

                downloaded_videos: list[Path] = []
                if videos:
                    video_dir = self._video_temp_dir()
                    for index, video in enumerate(videos, start=1):
                        label = "GIF" if video.kind == "gif" else "视频"
                        prefix = f"第 {index} 个{label}" if len(videos) > 1 else label
                        if not send_video_enabled:
                            if video.url:
                                notes.append(
                                    f"{prefix}（已关闭视频发送），直链：{video.url}"
                                )
                            else:
                                notes.append(f"{prefix}（已关闭视频发送），已尽量附带封面图。")
                            thumb = await self._download_thumbnail_fallback(
                                downloader, video
                            )
                            if thumb is not None:
                                image_bytes_list.append(thumb)
                            continue

                        if not video.url:
                            notes.append(f"{prefix}缺少可下载直链，已尝试附带封面图。")
                            thumb = await self._download_thumbnail_fallback(
                                downloader, video
                            )
                            if thumb is not None:
                                image_bytes_list.append(thumb)
                            continue

                        if video.kind == "gif" and self._is_gif_image_url(video.url):
                            try:
                                raw_gif = await downloader.download_image(
                                    video.url,
                                    allowed_hosts=IMAGE_ALLOWED_HOSTS | VIDEO_ALLOWED_HOSTS,
                                )
                                normalized_gif = await asyncio.to_thread(
                                    normalize_image_for_qq, raw_gif
                                )
                                image_bytes_list.append(normalized_gif)
                                continue
                            except Exception as exc:
                                logger.warning(f"推特 GIF 图片下载失败：{exc}")
                                notes.append(f"{prefix}下载失败，直链：{video.url}")
                                thumb = await self._download_thumbnail_fallback(
                                    downloader, video
                                )
                                if thumb is not None:
                                    image_bytes_list.append(thumb)
                                continue

                        try:
                            video_path = await downloader.download_video_to_file(
                                video.url, dest_dir=video_dir
                            )
                            if video.kind == "gif":
                                gif_bytes = await self._convert_gif_mp4_to_gif(video_path)
                                if gif_bytes is not None:
                                    try:
                                        video_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                    image_bytes_list.append(gif_bytes)
                                    continue
                            self._owned_video_paths[str(video_path)] = time.monotonic()
                            downloaded_videos.append(video_path)
                        except MediaTooLargeError as exc:
                            notes.append(f"{prefix}{exc}未发送视频，直链：{video.url}")
                            thumb = await self._download_thumbnail_fallback(
                                downloader, video
                            )
                            if thumb is not None:
                                image_bytes_list.append(thumb)
                        except (MediaDownloadError, OSError) as exc:
                            logger.warning(f"推特{prefix}下载失败：{exc}")
                            notes.append(f"{prefix}下载失败，直链：{video.url}")
                            thumb = await self._download_thumbnail_fallback(
                                downloader, video
                            )
                            if thumb is not None:
                                image_bytes_list.append(thumb)

                text = format_tweet_text(
                    tweet,
                    include_quote=include_quote,
                    notes=notes,
                )

                chains: list[list[object]] = []
                use_forward = (
                    len(image_bytes_list) >= 2
                    and self._multi_image_mode() == "forward"
                )
                if use_forward:
                    chains.append(
                        self._build_forward_chain(event, tweet, text, image_bytes_list)
                    )
                else:
                    chains.append(
                        self._build_direct_chain(event, text, image_bytes_list)
                    )

                video_cls = getattr(Comp, "Video", None)
                for video_path in downloaded_videos:
                    if video_cls is not None:
                        chains.append([video_cls.fromFileSystem(str(video_path))])

                logger.info(
                    "推特解析完成："
                    f"tweet_id={tweet.tweet_id}, provider={tweet.provider}, "
                    f"images={len(image_bytes_list)}, videos={len(downloaded_videos)}, "
                    f"mode={'forward' if use_forward else 'direct'}。"
                )
                return chains

    async def _send_all_chains(
        self, event: AstrMessageEvent, chains: list[list[object]]
    ):
        """Send preceding chains via event.send and return the final result to yield."""
        if not chains:
            return None
        for chain in chains[:-1]:
            await event.send(event.chain_result(chain))
        return event.chain_result(chains[-1])

    async def _handle_refs(
        self,
        event: AstrMessageEvent,
        refs: list[TweetRef],
        *,
        is_auto: bool,
    ) -> list[list[object]]:
        chains: list[list[object]] = []
        for ref in refs:
            try:
                chains.extend(await self._prepare_tweet_chains(event, ref))
            except (TwitterApiError, ProxyConfigError, MediaDownloadError) as exc:
                prefix = "推特转发失败：" if is_auto else "获取推文失败："
                chains.append(self._with_reply(event, [Comp.Plain(f"{prefix}{exc}")]))
            except Exception as exc:
                logger.exception("处理推特链接失败")
                prefix = "推特转发失败：" if is_auto else "获取推文失败："
                chains.append(
                    self._with_reply(
                        event,
                        [
                            Comp.Plain(
                                f"{prefix}{type(exc).__name__}。请查看 AstrBot 日志。"
                            )
                        ],
                    )
                )
        return chains

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def detect_twitter_link(self, event: AstrMessageEvent):
        """自动检测群消息中的推特/X链接并转发推文内容与媒体。"""
        if not bool(self.config.get("auto_detect_enabled", True)):
            return

        message = event.message_str or ""
        if _COMMAND_PREFIX_RE.match(message):
            return

        refs = extract_tweet_refs(message, *self._message_payloads(event))
        if not refs:
            return

        group_id = str(getattr(getattr(event, "message_obj", None), "group_id", ""))
        limit = self._bounded_int("max_links_per_message", 1, 1, 3)
        targets = [
            ref
            for ref in refs[:limit]
            if not self._is_recent_group_tweet(group_id, ref.tweet_id)
        ]
        if not targets:
            return

        event.stop_event()
        chains = await self._handle_refs(event, targets, is_auto=True)
        final_result = await self._send_all_chains(event, chains)
        if final_result is not None:
            yield final_result

    async def _run_manual_command(self, event: AstrMessageEvent, url: str = ""):
        raw_input = url.strip()
        refs: list[TweetRef] = []
        if raw_input:
            try:
                refs = [parse_tweet_url(raw_input)]
            except TwitterApiError:
                refs = extract_tweet_refs(raw_input)
        if not refs:
            refs = extract_tweet_refs(
                event.message_str or "", *self._message_payloads(event)
            )
        if not refs:
            yield event.plain_result("用法：/tw https://x.com/用户名/status/推文ID")
            return

        chains = await self._handle_refs(event, refs[:1], is_auto=False)
        final_result = await self._send_all_chains(event, chains)
        if final_result is not None:
            yield final_result

    @filter.command("tw")
    async def tw_command(self, event: AstrMessageEvent, url: str = ""):
        """手动抓取并转发推特/X推文。用法：/tw <推文链接>"""
        async for result in self._run_manual_command(event, url):
            yield result

    @filter.command("twitter")
    async def twitter_command(self, event: AstrMessageEvent, url: str = ""):
        """手动抓取并转发推特/X推文（/tw 别名）。用法：/twitter <推文链接>"""
        async for result in self._run_manual_command(event, url):
            yield result

    async def terminate(self):
        """Clean up temporary downloaded videos when the plugin unloads."""
        self._prune_expired_videos(force_all=True)

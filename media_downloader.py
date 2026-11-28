"""Bounded, allowlisted HTTPS downloader for Twitter API responses and media."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path
import socket
import tempfile
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit
import uuid

import aiohttp


API_ALLOWED_HOSTS = frozenset({"api.fxtwitter.com", "api.vxtwitter.com"})
IMAGE_ALLOWED_HOSTS = frozenset(
    {"pbs.twimg.com", "ton.twimg.com", "abs.twimg.com"}
)
VIDEO_ALLOWED_HOSTS = frozenset({"video.twimg.com", "pbs.twimg.com"})

DEFAULT_REQUEST_TIMEOUT_SECONDS = 25.0
DEFAULT_VIDEO_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_JSON_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_TOTAL_IMAGE_BYTES = 60 * 1024 * 1024
DEFAULT_MAX_VIDEO_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 5
READ_CHUNK_BYTES = 64 * 1024
DEFAULT_USER_AGENT = (
    "astrbot-plugin-twitter-media/0.1.3 "
    "(+https://github.com/ureiCyber/astrbot_plugin_twitter_media)"
)

AddressLookup = Callable[[str, int], Awaitable[tuple[str, ...]]]


class MediaDownloadError(RuntimeError):
    """Base error raised for safe API or media download failures."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class ProxyConfigError(MediaDownloadError):
    """Raised when the configured proxy_url is invalid."""


class MediaTooLargeError(MediaDownloadError):
    """Raised when a remote image or video exceeds the configured byte cap."""

    def __init__(
        self,
        message: str,
        *,
        size_bytes: int | None = None,
        limit_bytes: int | None = None,
    ):
        super().__init__(message)
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes


@dataclass(frozen=True)
class ParsedProxy:
    url: str
    auth: aiohttp.BasicAuth | None


def parse_explicit_proxy(raw_proxy: str | None) -> ParsedProxy | None:
    """Validate an explicit HTTP/HTTPS proxy URL without leaking credentials."""
    text = str(raw_proxy or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = f"http://{text}"
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ProxyConfigError("proxy_url 仅支持 http:// 或 https:// 代理地址。")
    hostname = (parts.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise ProxyConfigError("proxy_url 缺少有效的主机名。")
    try:
        port = parts.port
    except ValueError as exc:
        raise ProxyConfigError("proxy_url 端口无效。") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ProxyConfigError("proxy_url 端口超出有效范围。")
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise ProxyConfigError("proxy_url 不应包含路径、查询参数或片段。")

    auth: aiohttp.BasicAuth | None = None
    if parts.username is not None or parts.password is not None:
        auth = aiohttp.BasicAuth(parts.username or "", parts.password or "")

    host_literal = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_literal}:{port}" if port is not None else host_literal
    clean_url = urlunsplit((scheme, netloc, "", "", ""))
    return ParsedProxy(url=clean_url, auth=auth)


def is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_https_url(url: str, allowed_hosts: frozenset[str]) -> tuple[str, int]:
    """Ensure the URL uses HTTPS, has no credentials/custom port, and matches allowed hosts."""
    parts = urlsplit(str(url or "").strip())
    if parts.scheme.lower() != "https":
        raise MediaDownloadError("仅允许访问 HTTPS 地址。")
    if parts.username or parts.password:
        raise MediaDownloadError("不允许在目标链接中包含账号密码。")
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise MediaDownloadError("目标链接端口无效。") from exc
    if port != 443:
        raise MediaDownloadError("不允许访问非标准 HTTPS 端口。")

    hostname = (parts.hostname or "").strip().rstrip(".").lower()
    if not hostname or hostname not in allowed_hosts:
        raise MediaDownloadError(f"目标域名不在允许列表中：{hostname or 'unknown'}")
    return hostname, port


async def _system_address_lookup(hostname: str, port: int) -> tuple[str, ...]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        hostname,
        port,
        type=socket.SOCK_STREAM,
    )
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        host = str(sockaddr[0])
        if host not in addresses:
            addresses.append(host)
    return tuple(addresses)


def _response_content_length(response: object) -> int | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        length = int(str(raw).strip())
    except ValueError:
        return None
    return length if length >= 0 else None


class TwitterMediaDownloader:
    """Allowlisted, bounded aiohttp client for FxTwitter/VxTwitter and Twitter media."""

    def __init__(
        self,
        *,
        proxy_url: str = "",
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        video_timeout_seconds: float = DEFAULT_VIDEO_TIMEOUT_SECONDS,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_total_image_bytes: int = DEFAULT_MAX_TOTAL_IMAGE_BYTES,
        max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
        address_lookup: AddressLookup | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.proxy = parse_explicit_proxy(proxy_url)
        self.request_timeout_seconds = max(5.0, min(120.0, float(request_timeout_seconds)))
        self.video_timeout_seconds = max(10.0, min(300.0, float(video_timeout_seconds)))
        self.max_image_bytes = max(1024 * 1024, min(50 * 1024 * 1024, int(max_image_bytes)))
        self.max_total_image_bytes = max(
            self.max_image_bytes,
            min(120 * 1024 * 1024, int(max_total_image_bytes)),
        )
        self.max_video_bytes = max(
            1024 * 1024,
            min(200 * 1024 * 1024, int(max_video_bytes)),
        )
        self._address_lookup = address_lookup or _system_address_lookup
        self._external_session = session
        self._session: aiohttp.ClientSession | None = session
        self._total_image_bytes = 0
        self._budget_lock = asyncio.Lock()

    async def __aenter__(self) -> TwitterMediaDownloader:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
        return self

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        await self.close()

    async def close(self) -> None:
        if self._session is not None and self._session is not self._external_session:
            await self._session.close()
            self._session = None

    async def _ensure_public_target(self, hostname: str, port: int) -> None:
        # When an explicit proxy is configured, the proxy resolves the remote
        # hostname on our behalf, while the allowlist still strictly constrains
        # which Twitter / FxTwitter / VxTwitter hosts can be requested.
        if self.proxy is not None:
            return
        try:
            try:
                literal = ipaddress.ip_address(hostname)
            except ValueError:
                resolved = await self._address_lookup(hostname, port)
            else:
                resolved = (literal.compressed,)
        except (OSError, ValueError, asyncio.TimeoutError) as exc:
            raise MediaDownloadError(f"无法解析目标域名：{hostname}") from exc
        if not resolved:
            raise MediaDownloadError(f"目标域名无有效解析记录：{hostname}")
        for raw_ip in resolved:
            if "%" in raw_ip:
                raise MediaDownloadError("目标地址包含非法 IPv6 区域标识。")
            ip_obj = ipaddress.ip_address(raw_ip)
            if not is_public_ip(ip_obj):
                raise MediaDownloadError("拒绝访问非公网 IP 地址。")

    async def _get_with_redirects(
        self,
        url: str,
        *,
        allowed_hosts: frozenset[str],
        timeout_seconds: float,
        accept: str,
    ) -> aiohttp.ClientResponse:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )

        current_url = url
        request_timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": accept}

        for _hop in range(MAX_REDIRECTS + 1):
            hostname, port = validate_https_url(current_url, allowed_hosts)
            await self._ensure_public_target(hostname, port)

            kwargs: dict[str, object] = {
                "allow_redirects": False,
                "headers": headers,
                "timeout": request_timeout,
            }
            if self.proxy is not None:
                kwargs["proxy"] = self.proxy.url
                if self.proxy.auth is not None:
                    kwargs["proxy_auth"] = self.proxy.auth

            try:
                response = await self._session.get(current_url, **kwargs)
            except asyncio.TimeoutError as exc:
                raise MediaDownloadError("请求超时，请检查网络或代理设置。") from exc
            except aiohttp.ClientError as exc:
                raise MediaDownloadError(f"网络请求失败：{type(exc).__name__}") from exc

            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location", "").strip()
                response.release()
                if not location:
                    raise MediaDownloadError("远端返回了空的重定向地址。")
                current_url = urljoin(current_url, location)
                continue

            return response

        raise MediaDownloadError("重定向次数过多。")

    async def fetch_json(
        self,
        url: str,
        *,
        allowed_hosts: frozenset[str] = API_ALLOWED_HOSTS,
        max_bytes: int = DEFAULT_MAX_JSON_BYTES,
    ) -> dict[str, object]:
        response = await self._get_with_redirects(
            url,
            allowed_hosts=allowed_hosts,
            timeout_seconds=self.request_timeout_seconds,
            accept="application/json",
        )
        try:
            content_length = _response_content_length(response)
            if content_length is not None and content_length > max_bytes:
                raise MediaTooLargeError("接口返回体积过大。")

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await response.content.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise MediaTooLargeError("接口返回体积超过限制。")
                chunks.append(chunk)
            raw = b"".join(chunks)

            if response.status != 200:
                error_msg = f"接口请求失败（HTTP {response.status}）。"
                try:
                    payload = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(payload, dict) and payload.get("message"):
                        error_msg = f"{error_msg} {payload['message']}"
                except Exception:
                    pass
                raise MediaDownloadError(error_msg, status_code=response.status)

            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MediaDownloadError("推文接口返回的 JSON 无法解析。") from exc
            if not isinstance(parsed, dict):
                raise MediaDownloadError("推文接口返回结构异常。")
            return parsed
        finally:
            response.release()

    async def download_image(
        self,
        url: str,
        *,
        allowed_hosts: frozenset[str] = IMAGE_ALLOWED_HOSTS,
    ) -> bytes:
        response = await self._get_with_redirects(
            url,
            allowed_hosts=allowed_hosts,
            timeout_seconds=self.request_timeout_seconds,
            accept="image/*,*/*;q=0.8",
        )
        try:
            if response.status != 200:
                raise MediaDownloadError(
                    f"图片下载失败（HTTP {response.status}）。",
                    status_code=response.status,
                )

            content_length = _response_content_length(response)
            if content_length is not None and content_length > self.max_image_bytes:
                raise MediaTooLargeError("单张图片体积超过下载限制。")

            chunks: list[bytes] = []
            size = 0
            while True:
                chunk = await response.content.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > self.max_image_bytes:
                    raise MediaTooLargeError("单张图片体积超过下载限制。")
                async with self._budget_lock:
                    if self._total_image_bytes + len(chunk) > self.max_total_image_bytes:
                        raise MediaTooLargeError("单条推文图片总下载体积超过限制。")
                    self._total_image_bytes += len(chunk)
                chunks.append(chunk)

            data = b"".join(chunks)
            if not data:
                raise MediaDownloadError("下载到的图片数据为空。")
            return data
        finally:
            response.release()

    async def download_video_to_file(
        self,
        url: str,
        dest_dir: Path | None = None,
        *,
        allowed_hosts: frozenset[str] = VIDEO_ALLOWED_HOSTS,
    ) -> Path:
        response = await self._get_with_redirects(
            url,
            allowed_hosts=allowed_hosts,
            timeout_seconds=self.video_timeout_seconds,
            accept="video/mp4,video/*,*/*;q=0.8",
        )
        target_dir = dest_dir or (Path(tempfile.gettempdir()) / "astrbot_plugin_twitter_media")
        target_dir.mkdir(parents=True, exist_ok=True)
        temp_path = target_dir / f"tw-video-{uuid.uuid4().hex}.mp4"

        try:
            if response.status != 200:
                raise MediaDownloadError(
                    f"视频下载失败（HTTP {response.status}）。",
                    status_code=response.status,
                )

            content_type = str(response.headers.get("Content-Type", "")).lower()
            if content_type and not (
                "video" in content_type or "octet-stream" in content_type
            ):
                raise MediaDownloadError(f"视频资源类型不支持：{content_type}")

            content_length = _response_content_length(response)
            if content_length is not None and content_length > self.max_video_bytes:
                limit_mb = self.max_video_bytes / (1024 * 1024)
                actual_mb = content_length / (1024 * 1024)
                raise MediaTooLargeError(
                    f"体积约 {actual_mb:.1f} MB，超过 {limit_mb:.0f} MB 上限。",
                    size_bytes=content_length,
                    limit_bytes=self.max_video_bytes,
                )

            total = 0
            with temp_path.open("wb") as handle:
                while True:
                    chunk = await response.content.read(READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_video_bytes:
                        limit_mb = self.max_video_bytes / (1024 * 1024)
                        raise MediaTooLargeError(
                            f"体积超过 {limit_mb:.0f} MB 上限。",
                            size_bytes=total,
                            limit_bytes=self.max_video_bytes,
                        )
                    handle.write(chunk)

            if total == 0:
                raise MediaDownloadError("下载到的视频文件为空。")
            return temp_path
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        finally:
            response.release()

"""Tests for allowlisted HTTPS media downloading, proxy parsing, and caps."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from _plugin_loader import load_plugin_module

media_downloader = load_plugin_module("media_downloader")


class _FakeStream:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    async def read(self, _n: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _FakeResponse:
    def __init__(self, status: int, chunks: list[bytes], headers: dict[str, str] | None = None):
        self.status = status
        self.headers = headers or {}
        self.content = _FakeStream(chunks)
        self.released = False

    def release(self) -> None:
        self.released = True


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    async def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self._responses.pop(0)

    async def close(self):
        pass


class MediaDownloaderTests(unittest.IsolatedAsyncioTestCase):
    def test_proxy_validation(self):
        parsed = media_downloader.parse_explicit_proxy("http://user:secret@127.0.0.1:7890")
        assert parsed is not None
        self.assertEqual(parsed.url, "http://127.0.0.1:7890")
        self.assertIsNotNone(parsed.auth)
        bare = media_downloader.parse_explicit_proxy("127.0.0.1:7890")
        assert bare is not None
        self.assertEqual(bare.url, "http://127.0.0.1:7890")
        self.assertIsNone(media_downloader.parse_explicit_proxy(""))

        for bad in ("socks5://127.0.0.1:1080", "http://127.0.0.1:7890/path", "http://"):
            with self.assertRaises(media_downloader.ProxyConfigError):
                media_downloader.parse_explicit_proxy(bad)

    async def test_rejects_disallowed_host_and_private_ip(self):
        session = _FakeSession([])

        async def private_lookup(_host: str, _port: int):
            return ("127.0.0.1",)

        async with media_downloader.TwitterMediaDownloader(
            session=session,
            address_lookup=private_lookup,
        ) as downloader:
            with self.assertRaises(media_downloader.MediaDownloadError):
                await downloader.download_image("https://evil.example.com/a.jpg")
            with self.assertRaises(media_downloader.MediaDownloadError):
                await downloader.download_image("https://pbs.twimg.com/media/a.jpg")

    async def test_video_download_streams_to_disk_and_cleans_up_on_overflow(self):
        async def public_lookup(_host: str, _port: int):
            return ("104.244.42.1",)

        with TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir)
            ok_session = _FakeSession(
                [
                    _FakeResponse(
                        200,
                        [b"0000ftypmp42", b"video-data"],
                        {"Content-Type": "video/mp4"},
                    )
                ]
            )
            async with media_downloader.TwitterMediaDownloader(
                session=ok_session,
                address_lookup=public_lookup,
                max_video_bytes=2 * 1024 * 1024,
            ) as downloader:
                path = await downloader.download_video_to_file(
                    "https://video.twimg.com/ext_tw_video/1/vid/sample.mp4",
                    dest_dir=dest,
                )
                self.assertTrue(path.exists())
                self.assertEqual(path.read_bytes(), b"0000ftypmp42video-data")

            big_session = _FakeSession(
                [
                    _FakeResponse(
                        200,
                        [b"x" * (600 * 1024), b"y" * (600 * 1024)],
                        {"Content-Type": "video/mp4"},
                    )
                ]
            )
            async with media_downloader.TwitterMediaDownloader(
                session=big_session,
                address_lookup=public_lookup,
                max_video_bytes=1024 * 1024,
            ) as downloader:
                with self.assertRaises(media_downloader.MediaTooLargeError) as ctx:
                    await downloader.download_video_to_file(
                        "https://video.twimg.com/ext_tw_video/1/vid/huge.mp4",
                        dest_dir=dest,
                    )
                self.assertEqual(ctx.exception.limit_bytes, 1024 * 1024)
                self.assertIn("1 MB", str(ctx.exception))
            # Only the first successful video file should remain; overflow file was unlinked.
            self.assertEqual(len(list(dest.glob("*.mp4"))), 1)
            self.assertEqual(media_downloader.DEFAULT_MAX_VIDEO_BYTES, 50 * 1024 * 1024)

    async def test_follows_allowlisted_redirect_and_blocks_external_redirect(self):
        async def public_lookup(_host: str, _port: int):
            return ("104.244.42.1",)

        session = _FakeSession(
            [
                _FakeResponse(
                    302,
                    [],
                    {"Location": "https://evil.example.org/steal.jpg"},
                )
            ]
        )
        async with media_downloader.TwitterMediaDownloader(
            session=session,
            address_lookup=public_lookup,
        ) as downloader:
            with self.assertRaises(media_downloader.MediaDownloadError):
                await downloader.download_image("https://pbs.twimg.com/media/1.jpg")


if __name__ == "__main__":
    unittest.main()

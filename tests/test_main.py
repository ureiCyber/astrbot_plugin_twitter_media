"""End-to-end delivery contract tests for TwitterMediaPlugin."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from _plugin_loader import load_plugin_module

main = load_plugin_module("main")
media_downloader = load_plugin_module("media_downloader")
twitter_api = load_plugin_module("twitter_api")


def _png_bytes(color=(60, 120, 200), size=(200, 150)) -> bytes:
    buf = BytesIO()
    with Image.new("RGB", size, color) as img:
        img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeEvent:
    def __init__(self, message: str = "", message_id: str | int = "msg-1", group_id: str = "g-1"):
        self.message_str = message
        self.message_obj = SimpleNamespace(
            group_id=group_id,
            message_id=message_id,
            self_id="10086",
            message=[],
            raw_message=None,
        )
        self.stopped = False
        self.sent: list[object] = []

    def get_self_id(self) -> str:
        return "10086"

    def chain_result(self, chain):
        return ("chain", list(chain))

    def plain_result(self, text):
        return ("plain", text)

    def stop_event(self):
        self.stopped = True

    async def send(self, result):
        self.sent.append(result)


async def _collect(gen):
    return [item async for item in gen]


class TwitterPluginDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, **config):
        return main.TwitterMediaPlugin(
            object(),
            {
                "auto_detect_enabled": True,
                "dedupe_seconds": 60,
                "send_video_enabled": True,
                "allow_nsfw": False,
                **config,
            },
        )

    async def test_single_photo_sends_text_and_image_together_with_reply(self):
        tweet = twitter_api.TweetData(
            tweet_id="1001",
            url="https://x.com/alice/status/1001",
            author_name="Alice",
            author_screen_name="alice",
            created_at="2026-11-28 00:00",
            text="单图推文测试",
            photos=(
                twitter_api.TweetMedia(
                    kind="photo",
                    url="https://pbs.twimg.com/media/SINGLE.jpg?name=orig",
                ),
            ),
        )
        plugin = self._plugin()
        event = _FakeEvent("看看 https://x.com/alice/status/1001", message_id=9527)
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl
        fake_dl.download_image = AsyncMock(return_value=_png_bytes())

        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            results = await _collect(plugin.detect_twitter_link(event))

        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, [])
        self.assertEqual(len(results), 1)
        kind, chain = results[0]
        self.assertEqual(kind, "chain")
        self.assertEqual([c.type for c in chain], ["Reply", "Plain", "Image"])
        self.assertEqual(chain[0].id, "9527")
        self.assertIn("单图推文测试", chain[1].text)
        self.assertNotIn("原推：", chain[1].text)
        with Image.open(BytesIO(chain[2].data)) as decoded:
            self.assertEqual(decoded.format, "JPEG")

    async def test_multi_photo_sends_directly_in_one_reply_chain_by_default(self):
        tweet = twitter_api.TweetData(
            tweet_id="1002",
            url="https://x.com/bob/status/1002",
            author_name="Bob",
            author_screen_name="bob",
            created_at="2026-11-28 00:01",
            text="三图直发测试",
            photos=(
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/1.jpg?name=orig"),
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/2.jpg?name=orig"),
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/3.jpg?name=orig"),
            ),
        )
        plugin = self._plugin()
        event = _FakeEvent("https://twitter.com/bob/status/1002", message_id=8888)
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl
        fake_dl.download_image = AsyncMock(
            side_effect=[_png_bytes((200, 10, 10)), _png_bytes((10, 200, 10)), _png_bytes((10, 10, 200))]
        )

        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            results = await _collect(plugin.detect_twitter_link(event))

        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, [])
        self.assertEqual(len(results), 1)
        kind, chain = results[0]
        self.assertEqual(kind, "chain")
        self.assertEqual(
            [c.type for c in chain],
            ["Reply", "Plain", "Image", "Image", "Image"],
        )
        self.assertEqual(chain[0].id, "8888")
        self.assertIn("三图直发测试", chain[1].text)
        self.assertNotIn("原推：", chain[1].text)

    async def test_multi_photo_splits_into_merged_forward_nodes_when_configured(self):
        tweet = twitter_api.TweetData(
            tweet_id="10021",
            url="https://x.com/bob/status/10021",
            author_name="Bob",
            author_screen_name="bob",
            created_at="2026-11-28 00:01",
            text="三图合并转发测试",
            photos=(
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/1.jpg?name=orig"),
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/2.jpg?name=orig"),
                twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/3.jpg?name=orig"),
            ),
        )
        plugin = self._plugin(multi_image_mode="forward")
        event = _FakeEvent("https://twitter.com/bob/status/10021")
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl
        fake_dl.download_image = AsyncMock(
            side_effect=[_png_bytes((200, 10, 10)), _png_bytes((10, 200, 10)), _png_bytes((10, 10, 200))]
        )

        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            results = await _collect(plugin.detect_twitter_link(event))

        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, [])
        self.assertEqual(len(results), 1)
        kind, chain = results[0]
        self.assertEqual(kind, "chain")
        self.assertEqual([c.type for c in chain], ["Nodes"])
        nodes = chain[0].nodes
        # 1 text node + 3 individual image nodes
        self.assertEqual(len(nodes), 4)
        self.assertEqual([c.type for c in nodes[0].content], ["Plain"])
        self.assertIn("三图合并转发测试", nodes[0].content[0].text)
        self.assertNotIn("原推：", nodes[0].content[0].text)
        self.assertEqual(nodes[0].uin, "10086")
        self.assertEqual(nodes[0].name, "Bob (@bob)")
        for idx in range(1, 4):
            self.assertEqual([c.type for c in nodes[idx].content], ["Image"])

    async def test_video_tweet_sends_text_then_video_and_tracks_temp_cleanup(self):
        with TemporaryDirectory() as tmpdir:
            video_file = Path(tmpdir) / "sample.mp4"
            video_file.write_bytes(b"fake-mp4-data")

            tweet = twitter_api.TweetData(
                tweet_id="1003",
                url="https://x.com/carol/status/1003",
                author_name="Carol",
                author_screen_name="carol",
                created_at="2026-11-28 00:02",
                text="包含视频的推文",
                videos=(
                    twitter_api.TweetMedia(
                        kind="video",
                        url="https://video.twimg.com/ext_tw_video/1003/vid.mp4",
                        thumbnail_url="https://pbs.twimg.com/ext_tw_video_thumb/1003/thumb.jpg",
                    ),
                ),
            )
            plugin = self._plugin()
            event = _FakeEvent("https://x.com/carol/status/1003", message_id="m-video")
            fake_dl = AsyncMock()
            fake_dl.__aenter__.return_value = fake_dl
            fake_dl.download_video_to_file = AsyncMock(return_value=video_file)

            with (
                patch.object(plugin, "_create_downloader", return_value=fake_dl),
                patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
            ):
                results = await _collect(plugin.detect_twitter_link(event))

            # Preceding text message sent via event.send, final Video yielded once.
            self.assertTrue(event.stopped)
            self.assertEqual(len(event.sent), 1)
            self.assertEqual([c.type for c in event.sent[0][1]], ["Reply", "Plain"])
            self.assertEqual(len(results), 1)
            self.assertEqual([c.type for c in results[0][1]], ["Video"])
            self.assertEqual(results[0][1][0].path, str(video_file))
            # Temp video stays on disk until terminate() so AstrBot can send it.
            self.assertTrue(video_file.exists())

            await plugin.terminate()
            self.assertFalse(video_file.exists())

    async def test_oversized_video_falls_back_to_direct_link_and_thumbnail(self):
        video_url = "https://video.twimg.com/ext_tw_video/1004/huge.mp4"
        tweet = twitter_api.TweetData(
            tweet_id="1004",
            url="https://x.com/dave/status/1004",
            author_name="Dave",
            author_screen_name="dave",
            created_at="2026-11-28 00:03",
            text="超大视频推文",
            videos=(
                twitter_api.TweetMedia(
                    kind="video",
                    url=video_url,
                    thumbnail_url="https://pbs.twimg.com/ext_tw_video_thumb/1004.jpg",
                ),
            ),
        )
        plugin = self._plugin()
        self.assertEqual(plugin._max_video_mb(), 50)
        event = _FakeEvent("https://x.com/dave/status/1004")
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl
        fake_dl.download_video_to_file = AsyncMock(
            side_effect=media_downloader.MediaTooLargeError(
                "体积约 68.4 MB，超过 50 MB 上限。",
                size_bytes=int(68.4 * 1024 * 1024),
                limit_bytes=50 * 1024 * 1024,
            )
        )
        fake_dl.download_image = AsyncMock(return_value=_png_bytes())

        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            results = await _collect(plugin.detect_twitter_link(event))

        self.assertEqual(event.sent, [])
        self.assertEqual(len(results), 1)
        self.assertEqual([c.type for c in results[0][1]], ["Reply", "Plain", "Image"])
        body = results[0][1][1].text
        self.assertIn("50 MB", body)
        self.assertIn(video_url, body)
        self.assertNotIn("视频视频", body)

    async def test_gif_mp4_converts_to_inline_gif_when_available_and_falls_back_to_video(self):
        buf = BytesIO()
        f1 = Image.new("RGB", (32, 32), (200, 30, 30))
        f2 = Image.new("RGB", (32, 32), (30, 200, 30))
        try:
            f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=80, loop=0)
        finally:
            f1.close()
            f2.close()
        gif_bytes = buf.getvalue()

        with TemporaryDirectory() as tmpdir:
            gif_mp4_1 = Path(tmpdir) / "gif1.mp4"
            gif_mp4_1.write_bytes(b"fake-gif-mp4-1")
            gif_mp4_2 = Path(tmpdir) / "gif2.mp4"
            gif_mp4_2.write_bytes(b"fake-gif-mp4-2")

            tweet = twitter_api.TweetData(
                tweet_id="10041",
                url="https://x.com/giffer/status/10041",
                author_name="Giffer",
                author_screen_name="giffer",
                created_at="2026-11-28 00:04",
                text="动图推文",
                videos=(
                    twitter_api.TweetMedia(
                        kind="gif",
                        url="https://video.twimg.com/tweet_video/10041.mp4",
                        thumbnail_url="https://pbs.twimg.com/tweet_video_thumb/10041.jpg",
                    ),
                ),
            )
            plugin = self._plugin(dedupe_seconds=0)
            fake_dl = AsyncMock()
            fake_dl.__aenter__.return_value = fake_dl
            fake_dl.download_video_to_file = AsyncMock(side_effect=[gif_mp4_1, gif_mp4_2])

            with (
                patch.object(plugin, "_create_downloader", return_value=fake_dl),
                patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
                patch.object(plugin, "_convert_gif_mp4_to_gif", AsyncMock(return_value=gif_bytes)),
            ):
                event1 = _FakeEvent("https://x.com/giffer/status/10041")
                results1 = await _collect(plugin.detect_twitter_link(event1))

            # Converted to inline animated GIF image; temp MP4 deleted immediately.
            self.assertEqual(event1.sent, [])
            self.assertEqual([c.type for c in results1[0][1]], ["Reply", "Plain", "Image"])
            self.assertEqual(results1[0][1][2].data, gif_bytes)
            self.assertFalse(gif_mp4_1.exists())

            with (
                patch.object(plugin, "_create_downloader", return_value=fake_dl),
                patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
                patch.object(plugin, "_convert_gif_mp4_to_gif", AsyncMock(return_value=None)),
            ):
                event2 = _FakeEvent("https://x.com/giffer/status/10041")
                results2 = await _collect(plugin.detect_twitter_link(event2))

            # Without ffmpeg, cleanly falls back to sending the MP4 via Comp.Video.
            self.assertEqual(len(event2.sent), 1)
            self.assertEqual([c.type for c in results2[0][1]], ["Video"])
            self.assertEqual(results2[0][1][0].path, str(gif_mp4_2))
            self.assertTrue(gif_mp4_2.exists())
            await plugin.terminate()
            self.assertFalse(gif_mp4_2.exists())

    async def test_nsfw_hides_media_when_disallowed(self):
        tweet = twitter_api.TweetData(
            tweet_id="1005",
            url="https://x.com/eve/status/1005",
            author_name="Eve",
            author_screen_name="eve",
            created_at="",
            text="NSFW 正文",
            photos=(twitter_api.TweetMedia(kind="photo", url="https://pbs.twimg.com/media/NSFW.jpg"),),
            possibly_sensitive=True,
        )
        plugin = self._plugin(allow_nsfw=False)
        event = _FakeEvent("https://x.com/eve/status/1005")
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl

        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            results = await _collect(plugin.detect_twitter_link(event))

        fake_dl.download_image.assert_not_called()
        self.assertEqual([c.type for c in results[0][1]], ["Reply", "Plain"])
        self.assertIn("NSFW", results[0][1][1].text)

    async def test_deduplication_and_command_skip(self):
        tweet = twitter_api.TweetData(
            tweet_id="1006",
            url="https://x.com/frank/status/1006",
            author_name="Frank",
            author_screen_name="frank",
            created_at="",
            text="纯文本推文",
        )
        plugin = self._plugin(dedupe_seconds=60)
        fake_dl = AsyncMock()
        fake_dl.__aenter__.return_value = fake_dl

        # Auto-detector ignores explicit /tw command
        cmd_event = _FakeEvent("/tw https://x.com/frank/status/1006")
        self.assertEqual(await _collect(plugin.detect_twitter_link(cmd_event)), [])

        # First link is processed, second identical tweet ID via another domain is deduplicated
        with (
            patch.object(plugin, "_create_downloader", return_value=fake_dl),
            patch.object(main, "fetch_tweet", AsyncMock(return_value=tweet)),
        ):
            first = await _collect(
                plugin.detect_twitter_link(_FakeEvent("https://x.com/frank/status/1006"))
            )
            second = await _collect(
                plugin.detect_twitter_link(_FakeEvent("https://twitter.com/frank/status/1006"))
            )
            manual = await _collect(
                plugin.tw_command(_FakeEvent("/tw https://x.com/frank/status/1006"), "https://x.com/frank/status/1006")
            )

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(len(manual), 1)

    def test_proxy_toggle_and_priority_resolution(self):
        ctx_with_global = SimpleNamespace(
            get_config=lambda: {"http_proxy": "http://127.0.0.1:7891"}
        )

        # Disabled switch forces direct even if plugin & global proxies are set
        disabled_plugin = main.TwitterMediaPlugin(
            ctx_with_global,
            {"proxy_enabled": False, "proxy_url": "http://127.0.0.1:7890"},
        )
        self.assertEqual(disabled_plugin._resolve_proxy(), ("", "disabled"))

        # Enabled + plugin proxy_url takes highest precedence
        explicit_plugin = main.TwitterMediaPlugin(
            ctx_with_global,
            {"proxy_enabled": True, "proxy_url": "http://127.0.0.1:7890"},
        )
        self.assertEqual(
            explicit_plugin._resolve_proxy(), ("http://127.0.0.1:7890", "plugin")
        )

        # Enabled + blank plugin proxy_url falls back to AstrBot global http_proxy
        global_plugin = main.TwitterMediaPlugin(
            ctx_with_global,
            {"proxy_enabled": True, "proxy_url": ""},
        )
        self.assertEqual(
            global_plugin._resolve_proxy(), ("http://127.0.0.1:7891", "astrbot")
        )

        # Enabled + no plugin/AstrBot proxy falls back to env/system proxy
        plain_ctx = SimpleNamespace(get_config=lambda: {})
        env_plugin = main.TwitterMediaPlugin(plain_ctx, {"proxy_enabled": True})
        with patch.object(
            main.TwitterMediaPlugin,
            "_env_or_system_proxy",
            return_value=("http://127.0.0.1:7892", "system"),
        ):
            self.assertEqual(
                env_plugin._resolve_proxy(), ("http://127.0.0.1:7892", "system")
            )


if __name__ == "__main__":
    unittest.main()

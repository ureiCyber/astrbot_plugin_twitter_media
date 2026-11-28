"""Tests for Twitter / X URL extraction, FxTwitter/VxTwitter parsing, and formatting."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from _plugin_loader import load_plugin_module

media_downloader = load_plugin_module("media_downloader")
twitter_api = load_plugin_module("twitter_api")


class TweetUrlExtractionTests(unittest.TestCase):
    def test_extracts_and_deduplicates_across_domains_and_cards(self):
        text = (
            "看看这个 https://x.com/Alice_Dev/status/1888123456789012345?s=20&t=abc "
            "还有镜像 https://fxtwitter.com/Alice_Dev/status/1888123456789012345/photo/1 "
            "以及第二个 twitter.com/i/web/status/1999000000000000001。"
        )
        card = {
            "meta": {
                "detail_1": {
                    "qqdocurl": "https://vxtwitter.com/Bob/status/1777000000000000002?foo=1",
                }
            }
        }
        refs = twitter_api.extract_tweet_refs(text, card)
        self.assertEqual(
            [(r.screen_name, r.tweet_id) for r in refs],
            [
                ("Alice_Dev", "1888123456789012345"),
                ("i", "1999000000000000001"),
                ("Bob", "1777000000000000002"),
            ],
        )
        self.assertEqual(
            refs[0].canonical_url,
            "https://x.com/Alice_Dev/status/1888123456789012345",
        )

    def test_rejects_non_status_or_disallowed_urls(self):
        for bad in (
            "https://x.com/elonmusk",
            "https://example.com/user/status/12345",
            "https://user:pass@x.com/a/status/12345",
            "https://x.com:8443/a/status/12345",
        ):
            with self.assertRaises(twitter_api.TwitterApiError):
                twitter_api.parse_tweet_url(bad)


class TweetFetchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_fxtwitter_with_photos_video_and_quote(self):
        fx_payload = {
            "code": 200,
            "message": "OK",
            "tweet": {
                "id": "123456789",
                "url": "https://x.com/alice/status/123456789",
                "text": "主推正文 https://t.co/abc123",
                "created_at": "Wed Nov 26 12:00:00 +0000 2026",
                "created_timestamp": 1764158400,
                "author": {"name": "Alice", "screen_name": "alice"},
                "possibly_sensitive": False,
                "media": {
                    "photos": [
                        {
                            "url": "https://pbs.twimg.com/media/IMG1.jpg?format=jpg&name=large",
                            "width": 1200,
                            "height": 800,
                        }
                    ],
                    "videos": [
                        {
                            "type": "video",
                            "url": "https://video.twimg.com/ext_tw_video/1/vid/low.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/thumb.jpg",
                            "duration": 12.5,
                            "variants": [
                                {
                                    "content_type": "application/x-mpegURL",
                                    "url": "https://video.twimg.com/ext_tw_video/1/pl.m3u8",
                                },
                                {
                                    "content_type": "video/mp4",
                                    "bitrate": 832000,
                                    "url": "https://video.twimg.com/ext_tw_video/1/vid/mid.mp4",
                                },
                                {
                                    "content_type": "video/mp4",
                                    "bitrate": 2176000,
                                    "url": "https://video.twimg.com/ext_tw_video/1/vid/high.mp4",
                                },
                            ],
                        }
                    ],
                },
                "quote": {
                    "id": "987654321",
                    "text": "引用推文内容",
                    "author": {"name": "Bob", "screen_name": "bob"},
                    "media": {
                        "photos": [
                            {"url": "https://pbs.twimg.com/media/QIMG.png"}
                        ]
                    },
                },
            },
        }
        downloader = AsyncMock()
        downloader.fetch_json = AsyncMock(return_value=fx_payload)

        tweet = await twitter_api.fetch_tweet(
            "https://x.com/alice/status/123456789",
            downloader=downloader,
        )
        self.assertEqual(tweet.provider, "fxtwitter")
        self.assertEqual(tweet.text, "主推正文")
        self.assertEqual(len(tweet.photos), 1)
        self.assertIn("name=orig", tweet.photos[0].url)
        self.assertEqual(len(tweet.videos), 1)
        self.assertEqual(
            tweet.videos[0].url,
            "https://video.twimg.com/ext_tw_video/1/vid/high.mp4",
        )
        self.assertIsNotNone(tweet.quote)
        self.assertEqual(tweet.quote.author_screen_name, "bob")
        self.assertEqual(len(tweet.quote.photos), 1)

        formatted = twitter_api.format_tweet_text(tweet)
        self.assertIn("Alice (@alice)", formatted)
        self.assertIn("主推正文", formatted)
        self.assertIn("引用 Bob (@bob)", formatted)
        self.assertNotIn("原推：", formatted)
        self.assertNotIn("https://x.com/alice/status/123456789", formatted)

    async def test_falls_back_to_vxtwitter_when_fxtwitter_fails(self):
        vx_payload = {
            "tweetID": "555666777",
            "tweetURL": "https://twitter.com/carol/status/555666777",
            "user_name": "Carol",
            "user_screen_name": "carol",
            "text": "来自备用接口的推文",
            "date": "Thu Nov 27 00:00:00 +0000 2026",
            "date_epoch": 1764201600,
            "possibly_sensitive": False,
            "media_extended": [
                {
                    "type": "image",
                    "url": "https://pbs.twimg.com/media/VX1.jpg",
                    "size": {"width": 800, "height": 600},
                },
                {
                    "type": "gif",
                    "url": "https://video.twimg.com/tweet_video/VXGIF.mp4",
                    "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/VXGIF.jpg",
                    "size": {"width": 480, "height": 270},
                },
            ],
        }
        downloader = AsyncMock()
        downloader.fetch_json = AsyncMock(
            side_effect=[
                media_downloader.MediaDownloadError("FxTwitter 502", status_code=502),
                vx_payload,
            ]
        )

        tweet = await twitter_api.fetch_tweet(
            "https://twitter.com/carol/status/555666777",
            downloader=downloader,
        )
        self.assertEqual(tweet.provider, "vxtwitter")
        self.assertEqual(tweet.author_name, "Carol")
        self.assertEqual(len(tweet.photos), 1)
        self.assertEqual(len(tweet.videos), 1)
        self.assertEqual(tweet.videos[0].kind, "gif")

    async def test_parses_animated_gif_from_fxtwitter_all_and_vxtwitter(self):
        fx_payload = {
            "code": 200,
            "tweet": {
                "id": "777",
                "text": "GIF 测试",
                "author": {"name": "GifUser", "screen_name": "gifuser"},
                "media": {
                    "all": [
                        {
                            "type": "animated_gif",
                            "url": "https://video.twimg.com/tweet_video/FXGIF.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/FXGIF.jpg",
                        }
                    ]
                },
            },
        }
        downloader = AsyncMock()
        downloader.fetch_json = AsyncMock(return_value=fx_payload)
        tweet = await twitter_api.fetch_tweet("https://x.com/gifuser/status/777", downloader=downloader)
        self.assertEqual(len(tweet.videos), 1)
        self.assertEqual(tweet.videos[0].kind, "gif")
        self.assertEqual(tweet.videos[0].url, "https://video.twimg.com/tweet_video/FXGIF.mp4")

        vx_payload = {
            "tweetID": "778",
            "user_name": "GifUser2",
            "user_screen_name": "gifuser2",
            "text": "VX GIF 测试",
            "media_extended": [
                {
                    "type": "animated_gif",
                    "url": "https://video.twimg.com/tweet_video/VXGIF2.mp4",
                    "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/VXGIF2.jpg",
                }
            ],
        }
        downloader.fetch_json = AsyncMock(
            side_effect=[
                media_downloader.MediaDownloadError("FxTwitter 502", status_code=502),
                vx_payload,
            ]
        )
        tweet2 = await twitter_api.fetch_tweet("https://x.com/gifuser2/status/778", downloader=downloader)
        self.assertEqual(len(tweet2.videos), 1)
        self.assertEqual(tweet2.videos[0].kind, "gif")


if __name__ == "__main__":
    unittest.main()

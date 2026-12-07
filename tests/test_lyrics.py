# -*- coding: utf-8 -*-
"""多源歌词：解析、回退、失败冷却重试。

上游旧版歌词实现的断言（_fetch 返回 Lyrics|None、key 含 duration）已不适用：
本分支 _fetch 返回 (歌词, 是否失败)，key 只由 song_id 或歌名 + 歌手构成。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import httpx

from wisland.core.config import cfg
from wisland.services.lyrics import Lyrics, LyricsService, parse_lrc

TRACK = {"app_name": "Spotify", "title": "富士山下", "artist": "Eason Chan",
         "album": "What's Going On...?", "duration": 259}


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class LyricsParseTests(unittest.TestCase):
    def test_parse_lrc_drops_trailing_blank_lines(self):
        # 进度钉在曲尾时，结尾的空歌词行会让界面显示不出歌词
        lines = parse_lrc("[00:01.00]第一句\n[00:02.50]\n[00:03.00]\n")
        self.assertEqual(lines, [(1.0, "第一句")])

    def test_key_ignores_duration(self):
        # 本分支多源实现：key 只按 id / 歌名 + 歌手，时长不参与（与上游旧实现不同）
        self.assertEqual(LyricsService.key(dict(TRACK, duration=0)), LyricsService.key(TRACK))
        self.assertEqual(LyricsService.key(dict(TRACK, song_id="123")), "id:123")


class LyricsFetchTests(unittest.TestCase):
    def setUp(self):
        # 固定歌词源顺序，避免读到开发者本机 config.json 的 media.lyrics_sources
        override = patch.dict(cfg.data, {"media": {
            "lyrics": True, "lyrics_sources": "netease,lrclib,custom", "lyrics_custom_url": ""}})
        override.start()
        self.addCleanup(override.stop)
        self.service = LyricsService()
        self.service._client.close()

    def tearDown(self):
        self.service._client.close()

    def test_netease_hit_keeps_translation(self):
        def respond(request):
            self.assertEqual(request.url.host, "music.163.com")
            return httpx.Response(200, json={"lrc": {"lyric": "[00:07]Song"},
                                             "tlyric": {"lyric": "[00:07]翻译"}})

        self.service._client = _client(respond)
        lyrics, failed = self.service._fetch(dict(TRACK, song_id="123"))
        self.assertFalse(failed)
        self.assertEqual(lyrics.at(8), (0, "Song", "翻译"))

    def test_lrclib_fallback_selects_matching_recording(self):
        record = {"trackName": TRACK["title"], "artistName": TRACK["artist"],
                  "albumName": TRACK["album"], "duration": 259,
                  "syncedLyrics": "[00:12]Matched"}

        def respond(request):
            if request.url.host == "music.163.com":
                return httpx.Response(200, json={"result": {"songs": []}})
            self.assertEqual(request.url.host, "lrclib.net")
            if request.url.path.endswith("/get"):
                return httpx.Response(404)
            self.assertEqual(request.url.params["track_name"], TRACK["title"])
            return httpx.Response(200, json=[record])

        with patch.dict(cfg.data, media={"lyrics": True, "lyrics_sources": "netease,lrclib",
                                         "lyrics_custom_url": ""}):
            self.service._client = _client(respond)
            lyrics, failed = self.service._fetch(dict(TRACK))
        self.assertFalse(failed)
        self.assertIsNotNone(lyrics)
        self.assertEqual(lyrics.at(13), (0, "Matched", ""))

    def test_network_failure_is_reported_as_failed(self):
        def respond(request):
            raise httpx.ConnectError("offline", request=request)

        with patch.dict(cfg.data, media={"lyrics": True, "lyrics_sources": "netease,lrclib,custom",
                                         "lyrics_custom_url": ""}):
            self.service._client = _client(respond)
            lyrics, failed = self.service._fetch(dict(TRACK))
        self.assertIsNone(lyrics)
        self.assertTrue(failed)          # 有源报错且最终没拿到歌词：允许冷却后重试

    def test_no_lyrics_is_not_treated_as_failure(self):
        def respond(request):
            if request.url.host == "music.163.com":
                return httpx.Response(200, json={"result": {"songs": []}})
            if request.url.path.endswith("/get"):
                return httpx.Response(404)
            return httpx.Response(200, json=[])

        with patch.dict(cfg.data, media={"lyrics": True, "lyrics_sources": "netease,lrclib",
                                         "lyrics_custom_url": ""}):
            self.service._client = _client(respond)
            lyrics, failed = self.service._fetch(dict(TRACK))
        self.assertIsNone(lyrics)
        self.assertFalse(failed)         # 所有源都正常返回但没有歌词：按"确实没词"缓存

    def test_netease_search_tolerates_missing_or_odd_result(self):
        for payload in ({}, {"result": None}, {"result": []}, {"result": {"songs": None}},
                        {"result": {"songs": []}}, []):
            with self.subTest(payload=payload):
                self.service._client = _client(lambda request, p=payload: httpx.Response(200, json=p))
                self.assertEqual(self.service._netease_search("富士山下"), [])


class LyricsRetryTests(unittest.TestCase):
    """网络失败不能当成"这首歌没有歌词"，否则整首歌都不会再查。"""

    def setUp(self):
        override = patch.dict(cfg.data, {"media": {
            "lyrics": True, "lyrics_sources": "netease,lrclib,custom", "lyrics_custom_url": ""}})
        override.start()
        self.addCleanup(override.stop)
        self.service = LyricsService()
        self.service._client.close()          # 不连真实网络
        self.key = LyricsService.key(TRACK)

    def test_network_failure_is_retried_after_a_cooldown(self):
        with patch("wisland.services.lyrics.time.monotonic", return_value=100.0):
            self.service._done(self.key, None, True)
        self.assertIn(self.key, self.service._cache)
        self.assertIsNone(self.service._cache[self.key])
        self.assertEqual(self.service._retry_at[self.key], 145.0)   # 45 秒冷却
        with patch("wisland.services.lyrics.run_bg") as request:
            with patch("wisland.services.lyrics.time.monotonic", return_value=101.0):
                self.assertIsNone(self.service.get(TRACK))
                request.assert_not_called()          # 冷却中不重复请求
            with patch("wisland.services.lyrics.time.monotonic", return_value=200.0):
                self.assertIsNone(self.service.get(TRACK))
                request.assert_called_once()
        self.service._done(self.key, Lyrics([(0.0, "Song")], []))
        self.assertIn(self.key, self.service._cache)
        self.assertNotIn(self.key, self.service._retry_at)

    def test_repeated_failures_keep_negative_cache_and_retry_at(self):
        for now in (0.0, 100.0, 200.0):
            with patch("wisland.services.lyrics.time.monotonic", return_value=now):
                self.service._done(self.key, None, True)
        self.assertIsNone(self.service._cache[self.key])
        self.assertEqual(self.service._retry_at[self.key], 245.0)
        with patch("wisland.services.lyrics.run_bg") as request:
            with patch("wisland.services.lyrics.time.monotonic", return_value=244.0):
                self.assertIsNone(self.service.get(TRACK))
                request.assert_not_called()
            with patch("wisland.services.lyrics.time.monotonic", return_value=246.0):
                self.assertIsNone(self.service.get(TRACK))
                request.assert_called_once()


if __name__ == "__main__":
    unittest.main()

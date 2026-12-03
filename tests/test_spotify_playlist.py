"""Tests for Spotify playlist URL detection, API pagination, error handling, and /play flow."""

import unittest
from unittest.mock import AsyncMock, patch

import bot
from test_panel import (
    FakeGuild,
    FakeInteraction,
    FakeTextChannel,
    FakeVoiceChannel,
    get_buttons_by_id,
)


class FakeHTTPResponse:
    """Minimal async context manager stand-in for aiohttp.ClientResponse."""

    def __init__(
        self,
        status: int,
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def __aenter__(self) -> "FakeHTTPResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self) -> dict:
        return self._payload


class FakeClientSession:
    """Minimal aiohttp.ClientSession stand-in for mocking Spotify HTTP calls."""

    def __init__(self, post_responses: list[FakeHTTPResponse], get_responses: list[FakeHTTPResponse]) -> None:
        self._post_responses = list(post_responses)
        self._get_responses = list(get_responses)
        self.post_calls: list[dict] = []
        self.get_calls: list[dict] = []

    async def __aenter__(self) -> "FakeClientSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def post(self, url: str, *, data=None, auth=None) -> FakeHTTPResponse:
        self.post_calls.append({"url": url, "data": data, "auth": auth})
        return self._post_responses.pop(0)

    def get(self, url: str, *, params=None, headers=None) -> FakeHTTPResponse:
        self.get_calls.append({"url": url, "params": params, "headers": headers})
        return self._get_responses.pop(0)


def make_track_entry(
    idx: int,
    *,
    use_legacy_key: bool = False,
    is_playable: bool | None = True,
    is_local: bool = False,
    item_type: str = "track",
) -> dict:
    """Build a realistic Spotify playlist item payload."""
    media = {
        "type": item_type,
        "id": f"trk{idx}",
        "name": f"Track {idx}",
        "artists": [{"name": f"Artist {idx}"}],
        "album": {"name": f"Album {idx}"},
        "duration_ms": 180000 + idx * 1000,
        "external_urls": {"spotify": f"https://open.spotify.com/track/trk{idx}"},
        "is_local": is_local,
    }
    if is_playable is not None:
        media["is_playable"] = is_playable
    key = "track" if use_legacy_key else "item"
    return {"is_local": is_local, key: media}


class SpotifyPlaylistTests(unittest.IsolatedAsyncioTestCase):
    """Verify Spotify playlist parsing, API behavior, queue integration, and regressions."""

    def setUp(self) -> None:
        self._reset_state()

    def tearDown(self) -> None:
        self._reset_state()

    @staticmethod
    def _reset_state() -> None:
        for view in list(bot.control_panels.values()):
            view.stop()
        bot.panel_messages.clear()
        bot.control_panels.clear()
        bot.panel_locks.clear()
        bot.song_queues.clear()
        bot.current_playbacks.clear()
        bot.current_songs.clear()
        bot.playback_history.clear()
        bot.spotify_token_cache.clear()

    def test_spotify_url_and_id_parsing(self) -> None:
        """Detect valid/invalid Spotify playlist and track URLs."""
        self.assertTrue(
            bot.is_spotify_playlist_url(
                "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"
            )
        )
        self.assertEqual(
            bot.get_spotify_playlist_id(
                "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"
            ),
            "37i9dQZF1DXcBWIGoYBM5M",
        )
        self.assertEqual(
            bot.get_spotify_playlist_id(
                "https://open.spotify.com/intl-en/playlist/AbC123XyZ"
            ),
            "AbC123XyZ",
        )
        self.assertEqual(
            bot.get_spotify_playlist_id("spotify:playlist:AbC123XyZ"),
            "AbC123XyZ",
        )
        self.assertEqual(
            bot.get_spotify_playlist_id("spotify:user:alice:playlist:AbC123XyZ"),
            "AbC123XyZ",
        )

        # Invalid playlist URLs are detected as playlist links but fail ID validation.
        self.assertTrue(bot.is_spotify_playlist_url("https://open.spotify.com/playlist/"))
        self.assertIsNone(bot.get_spotify_playlist_id("https://open.spotify.com/playlist/"))
        self.assertIsNone(
            bot.get_spotify_playlist_id("https://open.spotify.com/playlist/bad!id")
        )
        self.assertIsNone(
            bot.get_spotify_playlist_id("https://open.spotify.com/playlist/abc/extra")
        )

        # Track URLs still resolve as tracks, not playlists.
        self.assertFalse(
            bot.is_spotify_playlist_url("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT")
        )
        self.assertEqual(
            bot.get_spotify_track_id(
                "https://open.spotify.com/intl-es/track/4cOdK2wGLETKBW3PvgPWqT"
            ),
            "4cOdK2wGLETKBW3PvgPWqT",
        )

    async def test_1_playlist_with_few_tracks_starts_first_and_queues_rest_in_order(self) -> None:
        """1. Playlist with a few tracks plays first, queues rest in order, updates controls."""
        guild = FakeGuild(501)
        text_channel = FakeTextChannel(601, guild)
        voice_channel = FakeVoiceChannel(701, "Music", guild)

        fake_playlist = {
            "name": "Road Trip",
            "spotify_url": "https://open.spotify.com/playlist/PL123",
            "tracks": [
                {
                    "title": f"Song {i}",
                    "artists": f"Artist {i}",
                    "album": f"Album {i}",
                    "duration_ms": 200000,
                    "spotify_url": f"https://open.spotify.com/track/sp{i}",
                }
                for i in range(1, 4)
            ],
            "unavailable_count": 0,
            "unsupported_count": 0,
            "total_items": 3,
        }

        async def fake_search(query: str) -> list[dict]:
            num = query.split()[-1]
            return [{"id": f"yt{num}", "title": query, "duration": 200}]

        def fake_extract(url: str) -> dict:
            vid = url.split("v=")[-1]
            return {
                "url": f"https://stream.example/{vid}",
                "title": f"YouTube {vid}",
                "thumbnail": f"https://img.example/{vid}.jpg",
            }

        with (
            patch.object(bot, "fetch_spotify_playlist", AsyncMock(return_value=fake_playlist)),
            patch.object(bot, "search_youtube", side_effect=fake_search),
            patch.object(bot, "extract_audio_info", side_effect=fake_extract),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            play_cmd = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(
                play_cmd, "https://open.spotify.com/playlist/PL123"
            )

            self.assertTrue(play_cmd.response.deferred)
            self.assertEqual(bot.current_songs[guild.id].spotify_title, "Song 1")
            self.assertEqual(bot.current_songs[guild.id].spotify_artist, "Artist 1")
            self.assertEqual(bot.current_songs[guild.id].spotify_album, "Album 1")
            self.assertEqual(
                bot.current_songs[guild.id].spotify_url,
                "https://open.spotify.com/track/sp1",
            )
            self.assertEqual(
                [s.spotify_title for s in bot.song_queues[guild.id]],
                ["Song 2", "Song 3"],
            )
            # Only one live panel was created, at the bottom of the channel.
            self.assertEqual(len(text_channel.live_messages), 1)
            panel = bot.panel_messages[guild.id]
            self.assertIs(text_channel.live_messages[-1], panel)
            self.assertIn("Song 1", panel.embed.description)

            # Natural next-track advancement works on queued playlist songs.
            finished = bot.current_songs[guild.id]
            token = bot.current_playbacks[guild.id]
            await bot.handle_song_finished(guild, guild.voice_client, finished, token, None)
            self.assertEqual(bot.current_songs[guild.id].spotify_title, "Song 2")
            self.assertEqual(len(text_channel.live_messages), 1)

            # /skip, /previous, /pause, /resume, and /stop all continue working.
            await bot.skip.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertEqual(bot.current_songs[guild.id].spotify_title, "Song 3")

            await bot.previous.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertEqual(bot.current_songs[guild.id].spotify_title, "Song 2")

            await bot.pause.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertEqual(
                get_buttons_by_id(bot.panel_messages[guild.id].view)["music:pause"].label,
                "Resume",
            )

            await bot.resume.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertEqual(
                get_buttons_by_id(bot.panel_messages[guild.id].view)["music:pause"].label,
                "Pause",
            )

            await bot.stop.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertNotIn(guild.id, bot.current_songs)
            self.assertEqual(bot.panel_messages[guild.id].embed.title, "Nothing Playing")

    async def test_2_playlist_pagination_across_multiple_api_pages(self) -> None:
        """2. Fetch and queue a multi-page playlist using GET /playlists/{id}/items."""
        page1_items = [make_track_entry(i) for i in range(1, 51)]
        page2_items = [make_track_entry(i, use_legacy_key=True) for i in range(51, 56)]
        page2_url = "https://api.spotify.com/v1/playlists/BIGPL/items?offset=50&limit=50"

        session = FakeClientSession(
            post_responses=[
                FakeHTTPResponse(200, {"access_token": "user-tok", "expires_in": 3600})
            ],
            get_responses=[
                FakeHTTPResponse(
                    200,
                    {
                        "name": "Big Playlist",
                        "external_urls": {
                            "spotify": "https://open.spotify.com/playlist/BIGPL"
                        },
                    },
                ),
                FakeHTTPResponse(200, {"items": page1_items, "next": page2_url}),
                FakeHTTPResponse(200, {"items": page2_items, "next": None}),
            ],
        )

        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session),
        ):
            playlist = await bot.fetch_spotify_playlist("BIGPL")

        self.assertEqual(playlist["name"], "Big Playlist")
        self.assertEqual(len(playlist["tracks"]), 55)
        self.assertEqual(playlist["tracks"][0]["title"], "Track 1")
        self.assertEqual(playlist["tracks"][49]["title"], "Track 50")
        self.assertEqual(playlist["tracks"][54]["title"], "Track 55")
        # Confirmed current /items endpoint + refresh_token grant used once (cached).
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(session.post_calls[0]["data"]["grant_type"], "refresh_token")
        self.assertEqual(
            session.get_calls[1]["url"],
            "https://api.spotify.com/v1/playlists/BIGPL/items",
        )
        self.assertEqual(session.get_calls[2]["url"], page2_url)
        self.assertIsNone(session.get_calls[2]["params"])

    async def test_3_playlist_submitted_while_song_is_playing_appends_preserving_queue(self) -> None:
        """3. Submitting a playlist while playing preserves current song and existing queue."""
        guild = FakeGuild(503)
        text_channel = FakeTextChannel(603, guild)
        voice_channel = FakeVoiceChannel(703, "Music", guild)

        fake_playlist = {
            "name": "Extra Tunes",
            "spotify_url": "https://open.spotify.com/playlist/PLAPPEND",
            "tracks": [
                {
                    "title": "PL Track 1",
                    "artists": "Artist A",
                    "album": "Album A",
                    "duration_ms": 190000,
                    "spotify_url": "https://open.spotify.com/track/pla1",
                },
                {
                    "title": "PL Track 2",
                    "artists": "Artist B",
                    "album": "Album B",
                    "duration_ms": 210000,
                    "spotify_url": "https://open.spotify.com/track/pla2",
                },
            ],
            "unavailable_count": 0,
            "unsupported_count": 0,
            "total_items": 2,
        }

        with (
            patch.object(
                bot,
                "extract_audio_info",
                return_value={"url": "https://stream/init", "title": "Initial YT", "thumbnail": None},
            ),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
            patch.object(bot, "fetch_spotify_playlist", AsyncMock(return_value=fake_playlist)),
            patch.object(
                bot,
                "search_youtube",
                side_effect=[
                    [{"id": "ytA", "title": "Artist A PL Track 1", "duration": 190}],
                    [{"id": "ytB", "title": "Artist B PL Track 2", "duration": 210}],
                ],
            ),
        ):
            # Start an initial YouTube song and queue one YouTube song first.
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=init1",
            )
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=queued1",
            )

            # Now submit the Spotify playlist while Initial YT is still playing.
            pl_cmd = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(
                pl_cmd, "https://open.spotify.com/playlist/PLAPPEND"
            )

        self.assertEqual(bot.current_songs[guild.id].url, "https://www.youtube.com/watch?v=init1")
        self.assertEqual(
            [song.url for song in bot.song_queues[guild.id]],
            [
                "https://www.youtube.com/watch?v=queued1",
                "https://www.youtube.com/watch?v=ytA",
                "https://www.youtube.com/watch?v=ytB",
            ],
        )
        # Still only one live panel at the bottom (no duplicate panels).
        self.assertEqual(len(text_channel.live_messages), 1)
        self.assertIn("Added **2** track(s)", pl_cmd.followup.messages[0].content)

    async def test_4_and_5_unavailable_unsupported_and_unmatched_items_are_skipped_and_reported(self) -> None:
        """4 & 5. Unavailable tracks, podcast episodes, and YouTube misses are skipped and reported."""
        raw_items = [
            make_track_entry(1),
            make_track_entry(2, is_playable=False),       # unavailable
            make_track_entry(3, is_local=True),           # local / unavailable
            {"item": None},                               # removed / unavailable
            make_track_entry(4, item_type="episode"),     # unsupported episode
            make_track_entry(5),                          # will fail YouTube match
            make_track_entry(6),
        ]

        tracks, unavailable, unsupported = bot.extract_playlist_tracks(raw_items)
        self.assertEqual([t["title"] for t in tracks], ["Track 1", "Track 5", "Track 6"])
        self.assertEqual(unavailable, 3)
        self.assertEqual(unsupported, 1)

        guild = FakeGuild(504)
        text_channel = FakeTextChannel(604, guild)
        voice_channel = FakeVoiceChannel(704, "Music", guild)

        playlist_payload = {
            "name": "Mixed Playlist",
            "spotify_url": "https://open.spotify.com/playlist/MIXED",
            "tracks": tracks,
            "unavailable_count": unavailable,
            "unsupported_count": unsupported,
            "total_items": len(raw_items),
        }

        async def fake_search(query: str) -> list[dict]:
            if "Track 5" in query:
                return []  # No YouTube match
            num = query.split()[-1]
            return [{"id": f"yt{num}", "title": query, "duration": 180}]

        with (
            patch.object(bot, "fetch_spotify_playlist", AsyncMock(return_value=playlist_payload)),
            patch.object(bot, "search_youtube", side_effect=fake_search),
            patch.object(
                bot,
                "extract_audio_info",
                return_value={"url": "https://stream/yt1", "title": "YT 1", "thumbnail": None},
            ),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            cmd = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(cmd, "https://open.spotify.com/playlist/MIXED")

        self.assertEqual(bot.current_songs[guild.id].spotify_title, "Track 1")
        self.assertEqual(
            [s.spotify_title for s in bot.song_queues[guild.id]],
            ["Track 6"],
        )
        summary = cmd.followup.messages[0].content
        self.assertIn("1 could not be matched on YouTube", summary)
        self.assertIn("3 unavailable track(s) skipped", summary)
        self.assertIn("1 unsupported item(s) skipped", summary)
        self.assertEqual(len(text_channel.live_messages), 1)

    async def test_6_inaccessible_empty_invalid_and_api_restriction_errors(self) -> None:
        """6. Handle 403 (with/without user token), 404, empty, invalid URL, 401 refresh, 429."""
        # 6a. 403 without SPOTIFY_REFRESH_TOKEN explains user OAuth requirement
        session_403_no_user = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "cc-tok", "expires_in": 3600})],
            get_responses=[
                FakeHTTPResponse(200, {"name": "Public List", "external_urls": {}}),
                FakeHTTPResponse(403, {}),
            ],
        )
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", None),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_403_no_user),
        ):
            with self.assertRaises(bot.SpotifyError) as ctx:
                await bot.fetch_spotify_playlist("PUB123")
        self.assertIn("SPOTIFY_REFRESH_TOKEN", str(ctx.exception))

        # 6b. 403 WITH SPOTIFY_REFRESH_TOKEN explains owner/collaborator restriction
        self._reset_state()
        session_403_user = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "u-tok", "expires_in": 3600})],
            get_responses=[FakeHTTPResponse(403, {})],
        )
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_403_user),
        ):
            with self.assertRaises(bot.SpotifyError) as ctx:
                await bot.fetch_spotify_playlist("PRIV123")
        self.assertIn("owned by or shared", str(ctx.exception))

        # 6c. 404 private/missing playlist via /play does not create a panel
        guild = FakeGuild(506)
        text_channel = FakeTextChannel(606, guild)
        voice_channel = FakeVoiceChannel(706, "Music", guild)
        session_404 = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "u-tok", "expires_in": 3600})],
            get_responses=[FakeHTTPResponse(404, {})],
        )
        self._reset_state()
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_404),
        ):
            cmd = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(cmd, "https://open.spotify.com/playlist/MISSING1")
        self.assertIn("could not be found", cmd.followup.messages[0].content)
        self.assertEqual(len(text_channel.sent_messages), 0)
        self.assertNotIn(guild.id, bot.panel_messages)

        # 6d. Empty playlist raises clear error
        self._reset_state()
        session_empty = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "u-tok", "expires_in": 3600})],
            get_responses=[
                FakeHTTPResponse(200, {"name": "Empty List", "external_urls": {}}),
                FakeHTTPResponse(200, {"items": [], "next": None}),
            ],
        )
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_empty),
        ):
            with self.assertRaises(bot.SpotifyError) as ctx:
                await bot.fetch_spotify_playlist("EMPTY1")
        self.assertIn("empty", str(ctx.exception).lower())

        # 6e. Expired token (401) refreshes once and succeeds
        self._reset_state()
        bot.spotify_token_cache["refresh_token"] = ("expired-tok", 9999999999.0)
        session_401 = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "fresh-tok", "expires_in": 3600})],
            get_responses=[
                FakeHTTPResponse(401, {}),
                FakeHTTPResponse(200, {"name": "Refreshed", "external_urls": {}}),
                FakeHTTPResponse(200, {"items": [make_track_entry(1)], "next": None}),
            ],
        )
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_401),
        ):
            result = await bot.fetch_spotify_playlist("REF1")
        self.assertEqual(result["name"], "Refreshed")
        self.assertEqual(len(session_401.post_calls), 1)

        # 6f. Rate limit (429) with long Retry-After raises clear error
        self._reset_state()
        session_429 = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "u-tok", "expires_in": 3600})],
            get_responses=[FakeHTTPResponse(429, {}, headers={"Retry-After": "30"})],
        )
        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot, "SPOTIFY_REFRESH_TOKEN", "rtok"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_429),
        ):
            with self.assertRaises(bot.SpotifyError) as ctx:
                await bot.fetch_spotify_playlist("RATE1")
        self.assertIn("rate-limited", str(ctx.exception))

        # 6g. Invalid playlist URL via /play replies clearly and creates no panel
        bad_pl_cmd = FakeInteraction(guild, text_channel, voice_channel)
        await bot.play.callback(bad_pl_cmd, "https://open.spotify.com/playlist/")
        self.assertIn("valid Spotify playlist", bad_pl_cmd.followup.messages[0].content)
        self.assertEqual(len(text_channel.sent_messages), 0)

    async def test_7_and_8_single_spotify_track_and_youtube_url_still_work(self) -> None:
        """7 & 8. Individual Spotify track URLs and YouTube URLs keep working."""
        guild = FakeGuild(507)
        text_channel = FakeTextChannel(607, guild)
        voice_channel = FakeVoiceChannel(707, "Music", guild)

        session_track = FakeClientSession(
            post_responses=[FakeHTTPResponse(200, {"access_token": "cc-tok", "expires_in": 3600})],
            get_responses=[
                FakeHTTPResponse(
                    200,
                    {
                        "name": "Single Track",
                        "artists": [{"name": "Solo Artist"}],
                        "album": {"name": "Solo Album"},
                        "duration_ms": 210000,
                        "external_urls": {
                            "spotify": "https://open.spotify.com/track/SINGLE1"
                        },
                    },
                )
            ],
        )

        with (
            patch.object(bot, "SPOTIFY_CLIENT_ID", "cid"),
            patch.object(bot, "SPOTIFY_CLIENT_SECRET", "csecret"),
            patch.object(bot.aiohttp, "ClientSession", return_value=session_track),
            patch.object(
                bot,
                "search_youtube",
                AsyncMock(return_value=[{"id": "ytSingle", "title": "Solo Artist Single Track", "duration": 210}]),
            ),
            patch.object(
                bot,
                "extract_audio_info",
                return_value={
                    "url": "https://stream/single",
                    "title": "Solo Artist - Single Track",
                    "thumbnail": "https://img/single.jpg",
                },
            ),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            # 7. Individual Spotify track URL
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://open.spotify.com/track/SINGLE1",
            )
            self.assertEqual(bot.current_songs[guild.id].spotify_title, "Single Track")
            self.assertEqual(
                bot.current_songs[guild.id].url,
                "https://www.youtube.com/watch?v=ytSingle",
            )

            # 8. Normal YouTube URL queues cleanly right after it
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=normalYT",
            )
            self.assertEqual(
                [s.url for s in bot.song_queues[guild.id]],
                ["https://www.youtube.com/watch?v=normalYT"],
            )


if __name__ == "__main__":
    unittest.main()

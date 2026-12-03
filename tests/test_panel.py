"""Tests for automatic Now Playing panel creation and lifecycle."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

import bot


def make_http_response(status: int, reason: str = "Error") -> SimpleNamespace:
    """Create a minimal fake aiohttp response for discord.HTTPException."""
    return SimpleNamespace(status=status, reason=reason)


class FakeMessage:
    """Minimal stand-in for discord.Message that records edits and deletes."""

    _next_id = 1000

    def __init__(
        self,
        content: str,
        embed: discord.Embed | None,
        view: discord.ui.View | None,
        *,
        channel: "FakeTextChannel | None" = None,
        edit_error: Exception | None = None,
        delete_error: Exception | None = None,
    ) -> None:
        FakeMessage._next_id += 1
        self.id = FakeMessage._next_id
        self.content = content
        self.embed = embed
        self.view = view
        self.channel = channel
        self.edit_error = edit_error
        self.delete_error = delete_error
        self.deleted = False
        self.edits: list[tuple[discord.Embed | None, discord.ui.View | None]] = []

    async def edit(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
    ) -> "FakeMessage":
        if self.edit_error is not None:
            raise self.edit_error
        if content is not None:
            self.content = content
        if embed is not None:
            self.embed = embed
        if view is not None:
            self.view = view
        self.edits.append((embed, view))
        return self

    async def delete(self) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class FakeTextChannel:
    """Minimal stand-in for a guild text channel."""

    def __init__(
        self,
        channel_id: int,
        guild: "FakeGuild",
        *,
        send_error: Exception | None = None,
        send_delay: float = 0.0,
    ) -> None:
        self.id = channel_id
        self.guild = guild
        self.send_error = send_error
        self.send_delay = send_delay
        self.sent_messages: list[FakeMessage] = []

    @property
    def live_messages(self) -> list[FakeMessage]:
        """Return messages in this channel that have not been deleted."""
        return [msg for msg in self.sent_messages if not msg.deleted]

    async def send(
        self,
        content: str = "",
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
    ) -> FakeMessage:
        if self.send_delay:
            await asyncio.sleep(self.send_delay)
        if self.send_error is not None:
            raise self.send_error
        message = FakeMessage(content, embed, view, channel=self)
        self.sent_messages.append(message)
        return message


class FakeVoiceChannel:
    """Minimal stand-in for a voice channel."""

    def __init__(self, channel_id: int, name: str, guild: "FakeGuild") -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild

    async def connect(self) -> "FakeVoiceClient":
        vc = FakeVoiceClient(self)
        self.guild.voice_client = vc
        return vc


class FakeVoiceClient:
    """Minimal stand-in for discord.VoiceClient."""

    def __init__(self, channel: FakeVoiceChannel) -> None:
        self.channel = channel
        self._connected = True
        self._playing = False
        self._paused = False
        self.last_after = None

    def is_connected(self) -> bool:
        return self._connected

    def is_playing(self) -> bool:
        return self._playing

    def is_paused(self) -> bool:
        return self._paused

    def play(self, source: object, *, after=None) -> None:
        self._playing = True
        self._paused = False
        self.last_after = after

    def pause(self) -> None:
        if self._playing:
            self._playing = False
            self._paused = True

    def resume(self) -> None:
        if self._paused:
            self._paused = False
            self._playing = True

    def stop(self) -> None:
        self._playing = False
        self._paused = False

    async def disconnect(self, *, force: bool = False) -> None:
        self._connected = False
        self._playing = False
        self._paused = False
        if self.channel.guild.voice_client is self:
            self.channel.guild.voice_client = None


class FakeGuild:
    """Minimal stand-in for discord.Guild."""

    def __init__(self, guild_id: int) -> None:
        self.id = guild_id
        self.voice_client: FakeVoiceClient | None = None


class FakeInteractionResponse:
    """Minimal stand-in for discord.InteractionResponse."""

    def __init__(self) -> None:
        self._done = False
        self.deferred = False
        self.messages: list[dict] = []
        self.last_message: FakeMessage | None = None

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False) -> None:
        self._done = True
        self.deferred = True

    async def send_message(
        self,
        content: str = "",
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        ephemeral: bool = False,
    ) -> None:
        self._done = True
        self.messages.append(
            {
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": ephemeral,
            }
        )
        self.last_message = FakeMessage(content, embed, view)


class FakeFollowup:
    """Minimal stand-in for interaction.followup."""

    def __init__(self) -> None:
        self.messages: list[FakeMessage] = []

    async def send(
        self,
        content: str = "",
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        ephemeral: bool = False,
        wait: bool = False,
    ) -> FakeMessage | None:
        message = FakeMessage(content, embed, view)
        message.ephemeral = ephemeral
        self.messages.append(message)
        return message if wait else None


class FakeInteraction:
    """Minimal stand-in for discord.Interaction."""

    def __init__(
        self,
        guild: FakeGuild,
        channel: FakeTextChannel | None,
        voice_channel: FakeVoiceChannel | None = None,
    ) -> None:
        self.guild = guild
        self.channel = channel
        self.user = SimpleNamespace(
            voice=SimpleNamespace(channel=voice_channel)
            if voice_channel is not None
            else None
        )
        self.response = FakeInteractionResponse()
        self.followup = FakeFollowup()

    async def original_response(self) -> FakeMessage:
        assert self.response.last_message is not None
        return self.response.last_message


def get_buttons_by_id(view: discord.ui.View) -> dict[str, discord.ui.Button]:
    """Return all PlaybackControls buttons keyed by custom_id."""
    return {
        item.custom_id: item
        for item in view.children
        if isinstance(item, discord.ui.Button) and item.custom_id is not None
    }


class PanelLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """Verify automatic Now Playing panel creation, updates, recovery, and isolation."""

    def setUp(self) -> None:
        self._clear_bot_state()

    def tearDown(self) -> None:
        self._clear_bot_state()

    @staticmethod
    def _clear_bot_state() -> None:
        for guild_id in list(bot.playlist_tasks.keys()):
            bot.cancel_playlist_tasks(guild_id)
        for view in list(bot.control_panels.values()):
            view.stop()
        bot.panel_messages.clear()
        bot.control_panels.clear()
        bot.panel_locks.clear()
        bot.playlist_tasks.clear()
        bot.playlist_locks.clear()
        bot.song_queues.clear()
        bot.current_playbacks.clear()
        bot.current_songs.clear()
        bot.playback_history.clear()
        bot.youtube_search_cache.clear()

    async def test_play_creates_panel_automatically_with_embed_and_four_buttons(self) -> None:
        """1. Playback starts with no panel reference -> panel is created."""
        guild = FakeGuild(101)
        text_channel = FakeTextChannel(201, guild)
        voice_channel = FakeVoiceChannel(301, "Music", guild)
        interaction = FakeInteraction(guild, text_channel, voice_channel)

        fake_info = {
            "url": "https://stream.example/audio1",
            "title": "First Test Song",
            "thumbnail": "https://img.example/thumb1.jpg",
        }

        with (
            patch.object(bot, "extract_audio_info", return_value=fake_info),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                interaction, "https://www.youtube.com/watch?v=song1"
            )

        self.assertEqual(len(text_channel.sent_messages), 1)
        panel_msg = text_channel.sent_messages[0]
        self.assertIs(bot.panel_messages[guild.id], panel_msg)
        self.assertIsInstance(bot.control_panels[guild.id], bot.PlaybackControls)

        # Embed and all four buttons are attached to the same message.
        self.assertIsNotNone(panel_msg.embed)
        self.assertEqual(panel_msg.embed.title, "First Test Song")
        self.assertEqual(panel_msg.embed.url, "https://www.youtube.com/watch?v=song1")
        self.assertEqual(panel_msg.embed.thumbnail.url, "https://img.example/thumb1.jpg")
        self.assertIn("Playing", panel_msg.embed.description)

        buttons = get_buttons_by_id(panel_msg.view)
        self.assertEqual(
            set(buttons.keys()),
            {"music:previous", "music:pause", "music:stop", "music:skip"},
        )
        self.assertEqual(buttons["music:pause"].label, "Pause")
        self.assertFalse(buttons["music:pause"].disabled)
        self.assertFalse(buttons["music:skip"].disabled)
        self.assertFalse(buttons["music:stop"].disabled)
        self.assertTrue(buttons["music:previous"].disabled)

    async def test_play_falls_back_to_interaction_followup_when_channel_send_forbidden(self) -> None:
        """If channel.send raises Forbidden, /play still creates the panel via followup."""
        guild = FakeGuild(102)
        forbidden = discord.Forbidden(make_http_response(403, "Forbidden"), "Missing Access")
        text_channel = FakeTextChannel(202, guild, send_error=forbidden)
        voice_channel = FakeVoiceChannel(302, "Music", guild)
        interaction = FakeInteraction(guild, text_channel, voice_channel)

        fake_info = {
            "url": "https://stream.example/audio_fb",
            "title": "Fallback Song",
            "thumbnail": "https://img.example/thumb_fb.jpg",
        }

        with (
            patch.object(bot, "extract_audio_info", return_value=fake_info),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                interaction, "https://www.youtube.com/watch?v=fallback1"
            )

        self.assertEqual(len(text_channel.sent_messages), 0)
        # First followup is "Playing the requested URL", second is the panel.
        self.assertEqual(len(interaction.followup.messages), 2)
        panel_msg = interaction.followup.messages[1]
        self.assertIs(bot.panel_messages[guild.id], panel_msg)
        self.assertEqual(panel_msg.embed.title, "Fallback Song")
        self.assertEqual(len(get_buttons_by_id(panel_msg.view)), 4)

    async def test_playback_with_existing_panel_edits_instead_of_duplicating(self) -> None:
        """2. Playback starts with an existing panel -> panel is edited, not duplicated."""
        guild = FakeGuild(103)
        text_channel = FakeTextChannel(203, guild)
        voice_channel = FakeVoiceChannel(303, "Music", guild)
        voice_client = await voice_channel.connect()
        voice_client.play(object())

        song1 = bot.Song(
            url="https://www.youtube.com/watch?v=first",
            channel=text_channel,
            title="Song One",
            thumbnail_url="https://img.example/1.jpg",
        )
        bot.current_songs[guild.id] = song1
        status1 = await bot.update_control_panel(
            guild, text_channel, create_if_missing=True
        )
        self.assertEqual(status1, "created")
        self.assertEqual(len(text_channel.sent_messages), 1)
        original_msg = text_channel.sent_messages[0]

        song2 = bot.Song(
            url="https://www.youtube.com/watch?v=second",
            channel=text_channel,
            title="Song Two",
            thumbnail_url="https://img.example/2.jpg",
        )
        bot.current_songs[guild.id] = song2
        status2 = await bot.update_control_panel(
            guild, text_channel, create_if_missing=True
        )
        self.assertEqual(status2, "updated")
        self.assertEqual(len(text_channel.sent_messages), 1)
        self.assertEqual(len(original_msg.edits), 1)
        self.assertEqual(original_msg.embed.title, "Song Two")
        self.assertIs(bot.panel_messages[guild.id], original_msg)

    async def test_queueing_moves_panel_to_bottom_and_natural_advance_keeps_it_last(self) -> None:
        """3. /play queueing and natural queue advance repost panel as the last message."""
        guild = FakeGuild(104)
        text_channel = FakeTextChannel(204, guild)
        voice_channel = FakeVoiceChannel(304, "Music", guild)

        info1 = {
            "url": "https://stream.example/a1",
            "title": "Track One",
            "thumbnail": "https://img.example/t1.jpg",
        }
        info2 = {
            "url": "https://stream.example/a2",
            "title": "Track Two",
            "thumbnail": "https://img.example/t2.jpg",
        }

        with (
            patch.object(bot, "extract_audio_info", side_effect=[info1, info2]),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            play1 = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(play1, "https://www.youtube.com/watch?v=t1")
            self.assertEqual(len(text_channel.live_messages), 1)
            first_panel = text_channel.live_messages[-1]
            self.assertEqual(first_panel.embed.title, "Track One")

            # Simulate chat activity pushing the panel up, then queue a second song.
            chat_msg = await text_channel.send("chatting in the channel")
            play2 = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(play2, "https://www.youtube.com/watch?v=t2")
            self.assertEqual(len(bot.song_queues[guild.id]), 1)
            self.assertTrue(first_panel.deleted)
            self.assertEqual(len(text_channel.live_messages), 2)
            self.assertIs(text_channel.live_messages[-1], bot.panel_messages[guild.id])
            self.assertIsNot(text_channel.live_messages[-1], chat_msg)
            second_panel = bot.panel_messages[guild.id]
            self.assertEqual(second_panel.embed.title, "Track One")

            # First song finishes naturally -> second song starts and panel moves to bottom.
            finished_song = bot.current_songs[guild.id]
            token = bot.current_playbacks[guild.id]
            await bot.handle_song_finished(
                guild, guild.voice_client, finished_song, token, None
            )

        self.assertTrue(second_panel.deleted)
        third_panel = bot.panel_messages[guild.id]
        self.assertIs(text_channel.live_messages[-1], third_panel)
        self.assertEqual(third_panel.embed.title, "Track Two")
        buttons = get_buttons_by_id(third_panel.view)
        self.assertFalse(buttons["music:previous"].disabled)

    async def test_deleted_inaccessible_or_expired_panel_is_replaced(self) -> None:
        """4. Deleted (404), Forbidden (403), or expired webhook (401) panel is replaced."""
        errors = [
            discord.NotFound(make_http_response(404, "Not Found"), "Unknown Message"),
            discord.Forbidden(make_http_response(403, "Forbidden"), "Missing Access"),
            discord.HTTPException(
                make_http_response(401, "Unauthorized"),
                {"code": 50027, "message": "Invalid Webhook Token"},
            ),
        ]

        for idx, edit_error in enumerate(errors):
            with self.subTest(error_type=type(edit_error).__name__, idx=idx):
                self._clear_bot_state()
                guild = FakeGuild(110 + idx)
                text_channel = FakeTextChannel(210 + idx, guild)
                voice_channel = FakeVoiceChannel(310 + idx, "Music", guild)
                vc = await voice_channel.connect()
                vc.play(object())
                bot.current_songs[guild.id] = bot.Song(
                    url=f"https://www.youtube.com/watch?v=r{idx}",
                    channel=text_channel,
                    title=f"Recovered Song {idx}",
                )

                await bot.update_control_panel(
                    guild, text_channel, create_if_missing=True
                )
                self.assertEqual(len(text_channel.sent_messages), 1)
                old_msg = text_channel.sent_messages[0]
                old_view = bot.control_panels[guild.id]
                old_msg.edit_error = edit_error

                status = await bot.update_control_panel(
                    guild, text_channel, create_if_missing=True
                )

                self.assertEqual(status, "created")
                self.assertEqual(len(text_channel.sent_messages), 2)
                new_msg = text_channel.sent_messages[1]
                self.assertIs(bot.panel_messages[guild.id], new_msg)
                self.assertIsNot(bot.panel_messages[guild.id], old_msg)
                self.assertTrue(old_view.is_finished())
                self.assertEqual(new_msg.embed.title, f"Recovered Song {idx}")

    async def test_concurrent_playback_events_do_not_create_duplicate_panels(self) -> None:
        """5. Two playback events close together -> only one panel created, second edits."""
        guild = FakeGuild(105)
        text_channel = FakeTextChannel(205, guild, send_delay=0.05)
        voice_channel = FakeVoiceChannel(305, "Music", guild)
        vc = await voice_channel.connect()
        vc.play(object())
        bot.current_songs[guild.id] = bot.Song(
            url="https://www.youtube.com/watch?v=race1",
            channel=text_channel,
            title="Concurrent Song",
        )

        statuses = await asyncio.gather(
            bot.update_control_panel(guild, text_channel, create_if_missing=True),
            bot.update_control_panel(guild, text_channel, create_if_missing=True),
        )

        self.assertEqual(sorted(statuses), ["created", "updated"])
        self.assertEqual(len(text_channel.sent_messages), 1)
        self.assertEqual(len(text_channel.sent_messages[0].edits), 1)

    async def test_guilds_maintain_separate_panels(self) -> None:
        """6. Each guild maintains its own panel independently."""
        guild_a = FakeGuild(106)
        guild_b = FakeGuild(107)
        chan_a = FakeTextChannel(206, guild_a)
        chan_b = FakeTextChannel(207, guild_b)
        vc_a = await FakeVoiceChannel(306, "Voice A", guild_a).connect()
        vc_b = await FakeVoiceChannel(307, "Voice B", guild_b).connect()
        vc_a.play(object())
        vc_b.play(object())

        bot.current_songs[guild_a.id] = bot.Song(
            url="https://www.youtube.com/watch?v=ga",
            channel=chan_a,
            title="Guild A Song",
        )
        bot.current_songs[guild_b.id] = bot.Song(
            url="https://www.youtube.com/watch?v=gb",
            channel=chan_b,
            title="Guild B Song",
        )

        await asyncio.gather(
            bot.update_control_panel(guild_a, chan_a, create_if_missing=True),
            bot.update_control_panel(guild_b, chan_b, create_if_missing=True),
        )

        self.assertEqual(len(chan_a.sent_messages), 1)
        self.assertEqual(len(chan_b.sent_messages), 1)
        self.assertEqual(bot.panel_messages[guild_a.id].embed.title, "Guild A Song")
        self.assertEqual(bot.panel_messages[guild_b.id].embed.title, "Guild B Song")
        self.assertIsNot(bot.panel_messages[guild_a.id], bot.panel_messages[guild_b.id])
        self.assertIsNot(bot.control_panels[guild_a.id], bot.control_panels[guild_b.id])

        # Updating guild A does not touch guild B's panel.
        bot.current_songs[guild_a.id].title = "Guild A Updated"
        await bot.update_control_panel(guild_a)
        self.assertEqual(len(chan_a.sent_messages[0].edits), 1)
        self.assertEqual(len(chan_b.sent_messages[0].edits), 0)
        self.assertEqual(chan_a.sent_messages[0].embed.title, "Guild A Updated")
        self.assertEqual(chan_b.sent_messages[0].embed.title, "Guild B Song")

    async def test_skip_previous_pause_resume_keep_panel_last_and_stop_does_not_repost(self) -> None:
        """Verify /pause, /resume, /skip, /previous repost panel last; /stop and /panel do not."""
        guild = FakeGuild(108)
        text_channel = FakeTextChannel(208, guild)
        voice_channel = FakeVoiceChannel(308, "Music", guild)

        info1 = {"url": "https://stream/1", "title": "Song 1", "thumbnail": None}
        info2 = {"url": "https://stream/2", "title": "Song 2", "thumbnail": None}
        info1_again = {"url": "https://stream/1b", "title": "Song 1", "thumbnail": None}

        with (
            patch.object(
                bot,
                "extract_audio_info",
                side_effect=[info1, info2, info1_again],
            ),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=s1",
            )
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=s2",
            )
            before_pause_panel = bot.panel_messages[guild.id]
            self.assertEqual(len(text_channel.live_messages), 1)

            # /pause moves panel to bottom with Paused status and Resume label
            await bot.pause.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertTrue(before_pause_panel.deleted)
            paused_panel = bot.panel_messages[guild.id]
            self.assertEqual(len(text_channel.live_messages), 1)
            self.assertIs(text_channel.live_messages[-1], paused_panel)
            self.assertIn("Paused", paused_panel.embed.description)
            self.assertEqual(get_buttons_by_id(paused_panel.view)["music:pause"].label, "Resume")

            # /resume moves panel to bottom with Playing status and Pause label
            await bot.resume.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertTrue(paused_panel.deleted)
            resumed_panel = bot.panel_messages[guild.id]
            self.assertEqual(len(text_channel.live_messages), 1)
            self.assertIs(text_channel.live_messages[-1], resumed_panel)
            self.assertIn("Playing", resumed_panel.embed.description)
            self.assertEqual(get_buttons_by_id(resumed_panel.view)["music:pause"].label, "Pause")

            # /skip moves panel to bottom showing Song 2 (old panel deleted)
            await bot.skip.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertTrue(resumed_panel.deleted)
            skipped_panel = bot.panel_messages[guild.id]
            self.assertEqual(len(text_channel.live_messages), 1)
            self.assertIs(text_channel.live_messages[-1], skipped_panel)
            self.assertEqual(skipped_panel.embed.title, "Song 2")

            # /previous moves panel to bottom showing Song 1 (old panel deleted)
            await bot.previous.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertTrue(skipped_panel.deleted)
            prev_panel = bot.panel_messages[guild.id]
            self.assertEqual(len(text_channel.live_messages), 1)
            self.assertIs(text_channel.live_messages[-1], prev_panel)
            self.assertEqual(prev_panel.embed.title, "Song 1")

            # /panel reuses existing panel in place and replies ephemerally
            panel_cmd = FakeInteraction(guild, text_channel, voice_channel)
            await bot.panel.callback(panel_cmd)
            self.assertFalse(prev_panel.deleted)
            self.assertIs(bot.panel_messages[guild.id], prev_panel)
            self.assertEqual(len(text_channel.live_messages), 1)
            self.assertEqual(len(panel_cmd.response.messages), 1)
            self.assertTrue(panel_cmd.response.messages[0]["ephemeral"])
            self.assertIn("already available", panel_cmd.response.messages[0]["content"])

            # /stop updates existing panel in place (does NOT repost a new panel)
            sent_before_stop = len(text_channel.sent_messages)
            await bot.stop.callback(FakeInteraction(guild, text_channel, voice_channel))
            self.assertEqual(len(text_channel.sent_messages), sent_before_stop)
            self.assertFalse(prev_panel.deleted)
            self.assertEqual(prev_panel.embed.title, "Nothing Playing")
            buttons = get_buttons_by_id(prev_panel.view)
            self.assertTrue(buttons["music:pause"].disabled)
            self.assertTrue(buttons["music:skip"].disabled)
            self.assertTrue(buttons["music:previous"].disabled)

    async def test_fresh_panel_created_after_simulated_restart(self) -> None:
        """After restart (empty in-memory dicts), first playback creates a fresh panel."""
        guild = FakeGuild(109)
        text_channel = FakeTextChannel(209, guild)
        voice_channel = FakeVoiceChannel(309, "Music", guild)

        fake_info = {
            "url": "https://stream/restart",
            "title": "After Restart",
            "thumbnail": "https://img.example/restart.jpg",
        }
        # Simulate restart: ensure all in-memory references are empty.
        self._clear_bot_state()
        self.assertEqual(bot.panel_messages, {})
        self.assertEqual(bot.control_panels, {})

        with (
            patch.object(bot, "extract_audio_info", return_value=fake_info),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=restart1",
            )

        self.assertEqual(len(text_channel.sent_messages), 1)
        self.assertEqual(bot.panel_messages[guild.id].embed.title, "After Restart")

    async def test_spotify_metadata_preserved_on_auto_created_panel(self) -> None:
        """Spotify track link still resolves and displays on the auto-created panel."""
        guild = FakeGuild(120)
        text_channel = FakeTextChannel(220, guild)
        voice_channel = FakeVoiceChannel(320, "Music", guild)

        resolved = {
            "youtube_url": "https://www.youtube.com/watch?v=sp123",
            "spotify_url": "https://open.spotify.com/track/abc123",
            "spotify_title": "Spotify Track",
            "spotify_artist": "Test Artist",
            "spotify_album": "Test Album",
        }
        fake_info = {
            "url": "https://stream/sp123",
            "title": "Test Artist - Spotify Track",
            "thumbnail": "https://img.example/sp.jpg",
        }

        with (
            patch.object(bot, "resolve_spotify_track", AsyncMock(return_value=resolved)),
            patch.object(bot, "extract_audio_info", return_value=fake_info),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://open.spotify.com/track/abc123",
            )

        self.assertEqual(len(text_channel.sent_messages), 1)
        embed = text_channel.sent_messages[0].embed
        self.assertEqual(embed.title, "Test Artist - Spotify Track")
        self.assertEqual(embed.url, "https://www.youtube.com/watch?v=sp123")
        self.assertIn("https://open.spotify.com/track/abc123", embed.description)
        self.assertIn("Test Artist", embed.description)

    async def test_manual_panel_creates_when_missing_and_handles_forbidden(self) -> None:
        """Manual /panel creates a panel when missing, including Forbidden fallback."""
        guild = FakeGuild(121)
        forbidden = discord.Forbidden(make_http_response(403, "Forbidden"), "Missing Access")
        text_channel = FakeTextChannel(221, guild, send_error=forbidden)
        panel_cmd = FakeInteraction(guild, text_channel)

        await bot.panel.callback(panel_cmd)

        self.assertEqual(len(text_channel.sent_messages), 0)
        self.assertEqual(len(panel_cmd.response.messages), 1)
        self.assertFalse(panel_cmd.response.messages[0]["ephemeral"])
        self.assertIsNotNone(panel_cmd.response.messages[0]["embed"])
        self.assertIsInstance(
            panel_cmd.response.messages[0]["view"], bot.PlaybackControls
        )
        self.assertIn(guild.id, bot.panel_messages)

    async def test_cross_guild_channel_is_not_used_for_panel_creation(self) -> None:
        """A channel belonging to another guild must not receive this guild's panel."""
        guild_a = FakeGuild(122)
        guild_b = FakeGuild(123)
        chan_b = FakeTextChannel(223, guild_b)

        status = await bot.update_control_panel(
            guild_a, chan_b, create_if_missing=True
        )

        self.assertEqual(status, "none")
        self.assertEqual(len(chan_b.sent_messages), 0)
        self.assertNotIn(guild_a.id, bot.panel_messages)

    async def test_desynced_panel_state_is_cleaned_up_and_recreated(self) -> None:
        """If control_panels has an entry without a message, a fresh panel is created."""
        guild = FakeGuild(124)
        text_channel = FakeTextChannel(224, guild)
        stale_view = bot.PlaybackControls(guild.id)
        bot.control_panels[guild.id] = stale_view
        bot.panel_messages[guild.id] = None  # type: ignore[assignment]

        status = await bot.update_control_panel(
            guild, text_channel, create_if_missing=True
        )

        self.assertEqual(status, "created")
        self.assertTrue(stale_view.is_finished())
        self.assertEqual(len(text_channel.sent_messages), 1)
        self.assertIs(bot.panel_messages[guild.id], text_channel.sent_messages[0])

    async def test_errors_and_queue_finished_do_not_show_or_repost_panel(self) -> None:
        """Errors and queue-finished/stopped events must not post a new panel."""
        guild = FakeGuild(125)
        text_channel = FakeTextChannel(225, guild)
        voice_channel = FakeVoiceChannel(325, "Music", guild)

        # Invalid URL error -> no panel created
        bad_play = FakeInteraction(guild, text_channel, voice_channel)
        await bot.play.callback(bad_play, "https://example.com/not-supported")
        self.assertEqual(len(text_channel.sent_messages), 0)
        self.assertNotIn(guild.id, bot.panel_messages)

        # yt-dlp error -> no panel created
        with patch.object(bot, "extract_audio_info", side_effect=ValueError("bad stream")):
            err_play = FakeInteraction(guild, text_channel, voice_channel)
            await bot.play.callback(err_play, "https://www.youtube.com/watch?v=broken")
        self.assertEqual(len(text_channel.sent_messages), 0)
        self.assertNotIn(guild.id, bot.panel_messages)

        # Start a valid song so one panel exists.
        fake_info = {"url": "https://stream/ok", "title": "Valid Song", "thumbnail": None}
        with (
            patch.object(bot, "extract_audio_info", return_value=fake_info),
            patch.object(bot.discord, "FFmpegPCMAudio", return_value=object()),
        ):
            await bot.play.callback(
                FakeInteraction(guild, text_channel, voice_channel),
                "https://www.youtube.com/watch?v=ok1",
            )
        self.assertEqual(len(text_channel.sent_messages), 1)
        active_panel = bot.panel_messages[guild.id]

        # Error while a song is playing does not repost the panel below the error.
        bad_play2 = FakeInteraction(guild, text_channel, voice_channel)
        await bot.play.callback(bad_play2, "not-a-url")
        self.assertEqual(len(text_channel.sent_messages), 1)
        self.assertFalse(active_panel.deleted)

        # Queue finishes naturally -> announces queue finished, does NOT repost a new panel.
        finished_song = bot.current_songs[guild.id]
        token = bot.current_playbacks[guild.id]
        guild.voice_client.stop()
        await bot.handle_song_finished(guild, guild.voice_client, finished_song, token, None)
        # Only the "The queue has finished!" text message was added, not a new panel.
        self.assertEqual(len(text_channel.sent_messages), 2)
        self.assertIn("queue has finished", text_channel.sent_messages[-1].content)
        self.assertIs(bot.panel_messages[guild.id], active_panel)
        self.assertEqual(active_panel.embed.title, "Nothing Playing")

    async def test_concurrent_move_to_bottom_leaves_only_one_live_panel(self) -> None:
        """Concurrent move_to_bottom calls serialize so only one live panel remains."""
        guild = FakeGuild(126)
        text_channel = FakeTextChannel(226, guild, send_delay=0.03)
        vc = await FakeVoiceChannel(326, "Music", guild).connect()
        vc.play(object())
        bot.current_songs[guild.id] = bot.Song(
            url="https://www.youtube.com/watch?v=race_move",
            channel=text_channel,
            title="Move Race Song",
        )

        await asyncio.gather(
            bot.update_control_panel(
                guild, text_channel, create_if_missing=True, move_to_bottom=True
            ),
            bot.update_control_panel(
                guild, text_channel, create_if_missing=True, move_to_bottom=True
            ),
        )

        self.assertEqual(len(text_channel.live_messages), 1)
        self.assertIs(text_channel.live_messages[0], bot.panel_messages[guild.id])


if __name__ == "__main__":
    unittest.main()

"""Discord music bot - starting point.

This file only sets up the basics for now:
- reads the bot token and the server (guild) ID from a .env file
- registers the /ping, /join, /leave, /play, /queue, /skip, /previous,
  /pause, /resume, /stop and /panel slash commands to that one server so they
  show up instantly
- /play uses yt-dlp to find a YouTube audio stream and FFmpeg to play it
- songs requested while something is already playing wait in a queue and play
  automatically one after another
- a Now Playing embed with the four playback buttons attached is sent with
  /panel, or automatically the first time a song starts in a server; the
  embed shows the video title, thumbnail and a link while a song plays
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

import discord
import yt_dlp
from discord import app_commands
from discord.abc import Messageable
from dotenv import load_dotenv

# Load DISCORD_TOKEN and GUILD_ID from the .env file that sits next to this script.
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")

# Both settings are required, so stop with a clear message if one of them is missing.
missing = []
if not TOKEN:
    missing.append("DISCORD_TOKEN")
if not GUILD_ID:
    missing.append("GUILD_ID")

if missing:
    print("Error: missing required value(s) in .env: " + ", ".join(missing))
    print("Your .env file should look like this:")
    print("  DISCORD_TOKEN=your_bot_token_here")
    print("  GUILD_ID=your_server_id_here")
    sys.exit(1)

try:
    GUILD_ID = int(GUILD_ID)
except ValueError:
    print("Error: GUILD_ID must be the numeric ID of your Discord server.")
    sys.exit(1)

# discord.Object is how Discord refers to a server by ID.
# Registering the slash command to a single server makes it appear right away,
# while global commands can take up to an hour to show up.
GUILD = discord.Object(id=GUILD_ID)


class MusicBot(discord.Client):
    """The bot itself. All slash commands live in self.tree."""

    def __init__(self) -> None:
        # The default intents are enough to run slash commands.
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        # setup_hook runs once, right after the bot logs in to Discord.
        try:
            await self.tree.sync(guild=GUILD)
        except discord.HTTPException as error:
            print(f"Error: could not register the slash commands: {error}")
            print(
                "Check that the bot is a member of the server from GUILD_ID "
                "and that it has the 'applications.commands' scope."
            )
            await self.close()
            return

        print("Slash commands registered to the server from GUILD_ID.")

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user}.")

        guild = discord.utils.get(self.guilds, id=GUILD_ID)
        if guild is None:
            print(f"Warning: the bot is not in the server with ID {GUILD_ID}.")
        else:
            print(f"Connected to the server '{guild.name}'.")


bot = MusicBot()


@dataclass
class Song:
    """A YouTube URL waiting to play, and the text channel that requested it.

    The title and thumbnail are filled in from yt-dlp when the song actually
    starts playing, so songs waiting in the queue can have them as None.
    """

    url: str
    channel: Messageable
    title: str | None = None
    thumbnail_url: str | None = None


# One list of waiting songs per server, stored by the server's ID.
song_queues: dict[int, list[Song]] = {}

# Every playback gets a unique token. The audio callback keeps a copy, so it
# can tell whether it is still the current song or an old one that was stopped.
current_playbacks: dict[int, object] = {}

# The song that is currently playing, stored by server ID for /queue.
current_songs: dict[int, Song] = {}

# Songs that finished or were skipped, one list per server, oldest first.
# /previous plays the newest entry and removes it from this history.
playback_history: dict[int, list[Song]] = {}


def clear_playback_state(guild: discord.Guild) -> None:
    """Forget the current song, queue and history for this server.

    Removing the token makes the old audio callback return early, so a manual
    stop does not start another song or announce that the queue finished.
    """
    current_playbacks.pop(guild.id, None)
    current_songs.pop(guild.id, None)
    song_queues.pop(guild.id, None)
    playback_history.pop(guild.id, None)


@bot.tree.command(
    name="ping",
    description="Check whether the bot is online.",
    guild=GUILD,
)
async def ping(interaction: discord.Interaction) -> None:
    """Reply with a simple pong message."""
    await interaction.response.send_message("Pong! The bot is online.")


@bot.tree.command(
    name="join",
    description="Ask the bot to join the voice channel you are in.",
    guild=GUILD,
)
async def join(interaction: discord.Interaction) -> None:
    """Connect the bot to the voice channel the user is currently in."""
    # A slash command can also be used in a text channel, so first check that
    # the user is actually in a voice channel right now.
    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel before you can use `/join`."
        )
        return

    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("`/join` only works in a server.")
        return

    channel = voice_state.channel

    # Joining can take a few seconds, so answer the command early (defer) and
    # send the real message afterwards with interaction.followup.
    await interaction.response.defer()

    # The bot may already be connected, for example to a different channel.
    existing_client = guild.voice_client
    if existing_client is not None:
        if existing_client.channel is not None and existing_client.channel.id == channel.id:
            await interaction.followup.send(
                f"I am already connected to **{channel.name}**."
            )
            return

        # It is somewhere else, so move it to the user's channel.
        clear_playback_state(guild)
        await existing_client.disconnect(force=True)

    try:
        await channel.connect()
    except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError) as error:
        await interaction.followup.send(f"I could not join that voice channel: {error}")
        return

    await interaction.followup.send(f"Joined **{channel.name}**.")


@bot.tree.command(
    name="leave",
    description="Ask the bot to leave the voice channel.",
    guild=GUILD,
)
async def leave(interaction: discord.Interaction) -> None:
    """Disconnect the bot from the voice channel it is in."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("`/leave` only works in a server.")
        return

    voice_client = guild.voice_client
    if voice_client is None:
        await interaction.response.send_message("I am not connected to a voice channel.")
        return

    # Remember the name before disconnecting, because after that the channel
    # information is no longer available.
    if voice_client.channel is not None:
        channel_name = voice_client.channel.name
    else:
        channel_name = "the voice channel"

    # Forget the queue and invalidate the current song before disconnecting,
    # so the audio callback does not try to continue playback afterwards.
    clear_playback_state(guild)

    try:
        await voice_client.disconnect()
    except discord.ClientException as error:
        await interaction.response.send_message(f"I could not leave that voice channel: {error}")
        return

    await interaction.response.send_message(f"Left **{channel_name}**.")
    await update_control_panel(guild)


# Options for yt-dlp. "bestaudio/best" asks for the best audio-only stream,
# and noplaylist keeps a video that is part of a playlist to just that video.
YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
}

# Options for FFmpeg. These keep a streamed connection alive and skip video.
FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


def is_youtube_url(url: str) -> bool:
    """Return True if the text looks like a YouTube video link."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    youtube_hosts = (
        "youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    )
    return parsed.scheme in ("http", "https") and host in youtube_hosts


def extract_audio_info(url: str) -> dict:
    """Ask yt-dlp for the audio stream URL and the video's metadata.

    The info includes the title and thumbnail, so one request provides both
    the stream to play and the details for the Now Playing embed.

    Talking to YouTube can take a few seconds and blocks while it waits, so
    /play calls this function with asyncio.to_thread instead of running it
    directly on the bot's event loop.
    """
    with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info or not info.get("url"):
        raise ValueError("yt-dlp did not return an audio stream for this URL.")

    return info


async def send_channel_message(channel: Messageable, message: str) -> None:
    """Send a message, but never let a failed send break playback."""
    try:
        await channel.send(message)
    except Exception as error:
        print(f"Could not send a message to the text channel: {error}")


def start_playback(
    guild: discord.Guild,
    voice_client: discord.VoiceClient,
    audio_url: str,
    song: Song,
) -> None:
    """Start one song and attach the callback that continues the queue."""
    source = discord.FFmpegPCMAudio(audio_url, **FFMPEG_OPTIONS)
    token = object()
    current_playbacks[guild.id] = token
    current_songs[guild.id] = song

    try:
        voice_client.play(
            source,
            after=lambda error: schedule_song_finished(
                guild, voice_client, song, token, error
            ),
        )
    except Exception:
        # Playback did not start, so this token must not stay registered.
        if current_playbacks.get(guild.id) is token:
            current_playbacks.pop(guild.id, None)
            current_songs.pop(guild.id, None)
        raise


async def play_song(
    guild: discord.Guild,
    voice_client: discord.VoiceClient,
    song: Song,
) -> None:
    """Get one song's audio stream and metadata, then start playing it.

    yt-dlp returns the title and thumbnail in the same request as the audio
    URL, so the song's metadata is filled in here without a second download.
    """
    info = await asyncio.to_thread(extract_audio_info, song.url)
    song.title = info.get("title")
    song.thumbnail_url = info.get("thumbnail")
    start_playback(guild, voice_client, info["url"], song)


def schedule_song_finished(
    guild: discord.Guild,
    voice_client: discord.VoiceClient,
    song: Song,
    token: object,
    error: Exception | None,
) -> None:
    """Hand a finished song from discord.py's audio thread to asyncio.

    The audio callback runs on a separate thread, where Discord coroutine
    operations cannot be called directly. run_coroutine_threadsafe puts the
    work on the bot's own event loop instead.
    """
    asyncio.run_coroutine_threadsafe(
        handle_song_finished(guild, voice_client, song, token, error),
        bot.loop,
    )


async def handle_song_finished(
    guild: discord.Guild,
    voice_client: discord.VoiceClient,
    finished_song: Song,
    token: object,
    error: Exception | None,
) -> None:
    """Play the next queued song, or announce that the queue is finished."""
    # /stop, /leave, /join or a newer /play has replaced this playback.
    if current_playbacks.get(guild.id) is not token:
        return

    # Remember the finished song before dropping its playback token. Because
    # the token has been checked, this cannot record the same song twice.
    playback_history.setdefault(guild.id, []).append(finished_song)
    current_playbacks.pop(guild.id, None)
    current_songs.pop(guild.id, None)

    if error is not None:
        print(f"Playback error: {error}")
        await send_channel_message(
            finished_song.channel,
            f"A song stopped unexpectedly: {error}",
        )

    # Do not continue if the bot was disconnected or moved to another channel.
    if guild.voice_client is not voice_client or not voice_client.is_connected():
        await update_control_panel(guild)
        return

    queue = song_queues.setdefault(guild.id, [])

    # Keep trying until a queued song starts successfully.
    while queue:
        next_song = queue.pop(0)
        try:
            await play_song(guild, voice_client, next_song)
        except Exception as next_error:
            await send_channel_message(
                next_song.channel,
                f"I could not play a queued song and skipped it: {next_error}",
            )
            continue
        await ensure_control_panel(guild, next_song.channel)
        return

    await send_channel_message(
        finished_song.channel,
        "The queue has finished! Add more songs with /play.",
    )
    await update_control_panel(guild)


DISCORD_MESSAGE_LIMIT = 2000


def split_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split a long message into chunks that fit Discord's limit."""
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = current + line + "\n" if current else line + "\n"
        if len(candidate) > limit:
            if current:
                parts.append(current.rstrip())
                current = line + "\n"
            else:
                parts.append(line[:limit])
                current = line[limit:] + "\n"
        else:
            current = candidate

    if current.rstrip():
        parts.append(current.rstrip())
    return parts or [text[:limit]]


@bot.tree.command(
    name="queue",
    description="Show the songs waiting to play on this server.",
    guild=GUILD,
)
async def queue(interaction: discord.Interaction) -> None:
    """Display the currently playing song and the waiting queue."""
    if interaction.guild is None:
        await interaction.response.send_message(
            "`/queue` only works in a server.", ephemeral=True
        )
        return

    guild = interaction.guild
    now_playing = current_songs.get(guild.id)
    queue_list = song_queues.get(guild.id, [])

    if now_playing is None and not queue_list:
        await interaction.response.send_message(
            "There are no songs waiting. Add one with /play.",
            ephemeral=True,
        )
        return

    lines: list[str] = []
    if now_playing is not None:
        lines.append("**Now playing:**")
        lines.append(f"- {now_playing.url}")
        lines.append("")

    if queue_list:
        lines.append("**Up next:**")
        for idx, song in enumerate(queue_list, start=1):
            lines.append(f"{idx}. {song.url}")
    else:
        lines.append("The queue is empty.")

    message = "\n".join(lines)
    parts = split_message(message)

    await interaction.response.send_message(parts[0], ephemeral=True)
    for part in parts[1:]:
        await interaction.followup.send(part, ephemeral=True)


@bot.tree.command(
    name="skip",
    description="Skip the current song and continue with the queue.",
    guild=GUILD,
)
async def skip(interaction: discord.Interaction) -> None:
    """Skip the current song and, if available, play the next queued song."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("`/skip` only works in a server.")
        return

    voice_client = await get_voice_client(interaction)
    if voice_client is None:
        return

    # Skipping controls the playback that everyone hears, so require the
    # caller to be in the same voice channel as the bot.
    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel before you can use `/skip`.",
            ephemeral=True,
        )
        return

    bot_channel = voice_client.channel
    if bot_channel is None or bot_channel.id != voice_state.channel.id:
        await interaction.response.send_message(
            "You need to be in my current voice channel to use `/skip`.",
            ephemeral=True,
        )
        return

    # This command works for both playing and paused audio.
    if not voice_client.is_playing() and not voice_client.is_paused():
        await interaction.response.send_message(
            "Nothing is playing right now.",
            ephemeral=True,
        )
        return

    # Getting the next audio stream can take a few seconds, so answer the
    # command now and send the real result afterwards.
    await interaction.response.defer()

    # Remember the song being skipped before dropping its playback token. The
    # token is then removed, so its audio callback cannot remember it twice.
    skipped_song = current_songs.get(guild.id)
    if skipped_song is not None:
        playback_history.setdefault(guild.id, []).append(skipped_song)

    # Remove the current playback token before stopping. The audio `after`
    # callback for that song will then return early, so it cannot advance the
    # queue too while /skip starts the next song itself.
    current_playbacks.pop(guild.id, None)
    current_songs.pop(guild.id, None)

    # stop() also closes the FFmpeg audio source; the bot stays in voice.
    voice_client.stop()

    queue = song_queues.setdefault(guild.id, [])

    # Keep trying until a queued song starts successfully.
    while queue:
        next_song = queue.pop(0)
        try:
            await play_song(guild, voice_client, next_song)
        except Exception as next_error:
            await send_channel_message(
                next_song.channel,
                f"I could not play a queued song and skipped it: {next_error}",
            )
            continue

        await interaction.followup.send("Skipped. Playing the next queued song.")
        await ensure_control_panel(guild, next_song.channel)
        return

    await interaction.followup.send(
        "Skipped the current song. The queue is empty."
    )
    await update_control_panel(guild)


@bot.tree.command(
    name="previous",
    description="Play the previously played song.",
    guild=GUILD,
)
async def previous(interaction: discord.Interaction) -> None:
    """Return to the previous song, keeping the current one queued."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "`/previous` only works in a server."
        )
        return

    voice_client = await get_voice_client(interaction)
    if voice_client is None:
        return

    # Like /skip, this controls the playback that everyone hears, so require
    # the caller to be in the same voice channel as the bot.
    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel before you can use `/previous`.",
            ephemeral=True,
        )
        return

    bot_channel = voice_client.channel
    if bot_channel is None or bot_channel.id != voice_state.channel.id:
        await interaction.response.send_message(
            "You need to be in my current voice channel to use `/previous`.",
            ephemeral=True,
        )
        return

    history = playback_history.get(guild.id, [])
    if not history:
        await interaction.response.send_message(
            "There is no previous song to play.",
            ephemeral=True,
        )
        return

    # Getting the old audio stream can take a few seconds, so answer the
    # command now and send the real result afterwards.
    await interaction.response.defer()

    # If a song is active, keep it at the front of the queue before replacing
    # it. It is therefore not lost: /skip can return to it later.
    if voice_client.is_playing() or voice_client.is_paused():
        current_song = current_songs.get(guild.id)
        if current_song is not None:
            song_queues.setdefault(guild.id, []).insert(0, current_song)

        # Invalidate the old token before stop(), so its callback returns
        # early and cannot also advance the queue or change history.
        current_playbacks.pop(guild.id, None)
        current_songs.pop(guild.id, None)

        # stop() also closes the FFmpeg audio source; the bot stays in voice.
        voice_client.stop()

    # Keep trying older history entries until one starts successfully.
    while history:
        previous_song = history.pop()
        try:
            await play_song(guild, voice_client, previous_song)
        except Exception as previous_error:
            await send_channel_message(
                previous_song.channel,
                f"I could not play the previous song and skipped it: "
                f"{previous_error}",
            )
            continue

        await interaction.followup.send("Playing the previous song.")
        await ensure_control_panel(guild, previous_song.channel)
        return

    await interaction.followup.send(
        "I could not play any previous song. Use /play to add one."
    )
    await update_control_panel(guild)


@bot.tree.command(
    name="play",
    description="Play a YouTube video in your voice channel.",
    guild=GUILD,
)
@app_commands.describe(url="A full YouTube video URL, like https://youtu.be/...")
async def play(interaction: discord.Interaction, url: str) -> None:
    """Play the audio of a single YouTube video."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("`/play` only works in a server.")
        return

    # Reject anything that is clearly not a YouTube link before doing any work.
    if not is_youtube_url(url):
        await interaction.response.send_message(
            "That does not look like a YouTube link. Please paste a full video "
            "URL, for example `https://www.youtube.com/watch?v=dQw4w9WgXcQ`."
        )
        return

    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel before you can use `/play`."
        )
        return

    # If something is already playing (or paused), add this URL to the queue
    # instead of rejecting it. Queue position 1 is the next song to play.
    voice_client = guild.voice_client
    if voice_client is not None and (
        voice_client.is_playing() or voice_client.is_paused()
    ):
        queue = song_queues.setdefault(guild.id, [])
        queue.append(Song(url=url, channel=interaction.channel))
        await interaction.response.send_message(
            f"Added the song to the queue at position {len(queue)}.",
            ephemeral=True,
        )
        return

    channel = voice_state.channel

    # Fetching the audio stream takes a few seconds, so answer the command now
    # and send the real result afterwards with interaction.followup.
    await interaction.response.defer()

    try:
        info = await asyncio.to_thread(extract_audio_info, url)
    except (yt_dlp.utils.YoutubeDLError, ValueError) as error:
        await interaction.followup.send(f"I could not get that video's audio: {error}")
        return

    # Join the user's channel, or move there if the bot is already elsewhere.
    voice_client = guild.voice_client
    try:
        if voice_client is None:
            voice_client = await channel.connect()
        elif voice_client.channel is None or voice_client.channel.id != channel.id:
            await voice_client.disconnect(force=True)
            voice_client = await channel.connect()
    except (discord.DiscordException, asyncio.TimeoutError) as error:
        await interaction.followup.send(f"I could not join that voice channel: {error}")
        return

    # FFmpegPCMAudio starts FFmpeg, which turns the stream into the PCM audio
    # that discord.py sends to the voice channel.
    song = Song(
        url=url,
        channel=interaction.channel,
        title=info.get("title"),
        thumbnail_url=info.get("thumbnail"),
    )
    try:
        start_playback(guild, voice_client, info["url"], song)
    except Exception as error:
        await interaction.followup.send(f"I could not play that audio: {error}")
        return

    await interaction.followup.send("Playing the requested YouTube video.")
    await ensure_control_panel(guild, interaction.channel)


async def get_voice_client(
    interaction: discord.Interaction,
) -> discord.VoiceClient | None:
    """Return the bot's voice client, or reply with an error and return None.

    /pause, /resume and /stop all need the same checks, so they share this.
    """
    if interaction.guild is None:
        await interaction.response.send_message("This command only works in a server.")
        return None

    voice_client = interaction.guild.voice_client
    if voice_client is None:
        await interaction.response.send_message(
            "I am not connected to a voice channel."
        )
        return None

    return voice_client


@bot.tree.command(
    name="pause",
    description="Pause the audio that is currently playing.",
    guild=GUILD,
)
async def pause(interaction: discord.Interaction) -> None:
    """Pause the current song."""
    voice_client = await get_voice_client(interaction)
    if voice_client is None:
        return

    if voice_client.is_paused():
        await interaction.response.send_message("The audio is already paused.")
        return

    if not voice_client.is_playing():
        await interaction.response.send_message("Nothing is playing right now.")
        return

    voice_client.pause()
    await interaction.response.send_message("Paused the audio.")
    await update_control_panel(interaction.guild)


@bot.tree.command(
    name="resume",
    description="Resume the audio that is paused.",
    guild=GUILD,
)
async def resume(interaction: discord.Interaction) -> None:
    """Resume the paused song."""
    voice_client = await get_voice_client(interaction)
    if voice_client is None:
        return

    if voice_client.is_playing():
        await interaction.response.send_message("The audio is already playing.")
        return

    if not voice_client.is_paused():
        await interaction.response.send_message("Nothing is playing right now.")
        return

    voice_client.resume()
    await interaction.response.send_message("Resumed the audio.")
    await update_control_panel(interaction.guild)


@bot.tree.command(
    name="stop",
    description="Stop the current audio without leaving the voice channel.",
    guild=GUILD,
)
async def stop(interaction: discord.Interaction) -> None:
    """Stop the current song and let discord.py clean up the audio source."""
    voice_client = await get_voice_client(interaction)
    if voice_client is None:
        return

    if not voice_client.is_playing() and not voice_client.is_paused():
        await interaction.response.send_message("Nothing is playing right now.")
        return

    # Invalidate the current playback before stopping. The after callback then
    # knows this was a manual stop, so it will not play the next song or
    # announce that the queue finished.
    if interaction.guild is not None:
        clear_playback_state(interaction.guild)

    # stop() also closes the FFmpeg audio source; the bot stays in voice.
    voice_client.stop()
    await interaction.response.send_message(
        "Stopped the audio and cleared the queue. "
        "I am still connected to the voice channel."
    )
    await update_control_panel(interaction.guild)


class PlaybackControls(discord.ui.View):
    """One set of playback buttons for one Discord server."""

    def __init__(self, guild_id: int) -> None:
        # timeout=None keeps the buttons usable until the bot stops.
        super().__init__(timeout=None)
        self.guild_id = guild_id

    def refresh_state(self, guild: discord.Guild | None) -> None:
        """Set button labels and disabled states from this server's playback."""
        voice_client = guild.voice_client if guild is not None else None
        connected = voice_client is not None and voice_client.is_connected()
        active = connected and (
            voice_client.is_playing() or voice_client.is_paused()
        )
        paused = connected and voice_client.is_paused()
        history = (
            playback_history.get(guild.id, [])
            if guild is not None
            else []
        )

        for item in self.children:
            if not isinstance(item, discord.ui.Button) or item.custom_id is None:
                continue

            if item.custom_id == "music:pause":
                item.label = "Resume" if paused else "Pause"
            if item.custom_id == "music:previous":
                item.disabled = not (connected and bool(history))
            elif item.custom_id == "music:pause":
                item.disabled = not active
            elif item.custom_id == "music:skip":
                item.disabled = not active
            elif item.custom_id == "music:stop":
                item.disabled = not connected

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow only users in this server's bot voice channel."""
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id:
            await interaction.response.send_message(
                "These playback controls belong to a different server.",
                ephemeral=True,
            )
            return False

        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            await interaction.response.send_message(
                "I am not connected to a voice channel.",
                ephemeral=True,
            )
            return False

        voice_state = interaction.user.voice
        if voice_state is None or voice_state.channel is None:
            await interaction.response.send_message(
                "You need to be in a voice channel to use these controls.",
                ephemeral=True,
            )
            return False

        bot_channel = voice_client.channel
        if bot_channel is None or bot_channel.id != voice_state.channel.id:
            await interaction.response.send_message(
                "You need to be in my current voice channel to use these controls.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Previous",
        style=discord.ButtonStyle.secondary,
        custom_id="music:previous",
        emoji="⏮️",
    )
    async def previous_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        """Run the existing /previous logic, which also refreshes the panel."""
        await call_playback_command(previous, interaction)

    @discord.ui.button(
        label="Pause",
        style=discord.ButtonStyle.primary,
        custom_id="music:pause",
        emoji="⏸️",
    )
    async def pause_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        """Run /pause or /resume, whichever matches the current state.

        The slash command refreshes the control panel itself, so the button
        does not need to do it again.
        """
        command = pause
        voice_client = interaction.guild.voice_client
        if voice_client is not None and voice_client.is_paused():
            command = resume

        await call_playback_command(command, interaction)

    @discord.ui.button(
        label="Stop",
        style=discord.ButtonStyle.danger,
        custom_id="music:stop",
        emoji="⏹️",
    )
    async def stop_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        """Run the existing /stop logic, which also refreshes the panel."""
        await call_playback_command(stop, interaction)

    @discord.ui.button(
        label="Skip",
        style=discord.ButtonStyle.primary,
        custom_id="music:skip",
        emoji="⏭️",
    )
    async def skip_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        """Run the existing /skip logic, which also refreshes the panel."""
        await call_playback_command(skip, interaction)


# The bot remembers one panel message and one view per server.
panel_messages: dict[int, discord.Message] = {}
control_panels: dict[int, PlaybackControls] = {}


def build_now_playing_embed(guild: discord.Guild) -> discord.Embed:
    """Build the embed shown on this server's control panel message.

    While a song is playing (or paused), the embed shows the video title,
    a link, the thumbnail and the playback status. Otherwise it shows that
    nothing is playing, so the panel never looks stale.
    """
    voice_client = guild.voice_client
    active = (
        voice_client is not None
        and voice_client.is_connected()
        and (voice_client.is_playing() or voice_client.is_paused())
    )
    song = current_songs.get(guild.id)

    if active and song is not None:
        status = "⏸️ Paused" if voice_client.is_paused() else "▶️ Playing"

        # Discord limits embed titles to 256 characters, and a few YouTube
        # titles are longer, so trim the rare long one.
        title = song.title or song.url
        if len(title) > 256:
            title = title[:255] + "…"

        embed = discord.Embed(title=title, url=song.url, description=status)
        embed.set_author(name="Now Playing")
        if song.thumbnail_url:
            embed.set_thumbnail(url=song.thumbnail_url)
        return embed

    return discord.Embed(
        title="Nothing Playing",
        description="Add more songs with /play.",
    )


async def update_control_panel(guild: discord.Guild | None) -> None:
    """Refresh a server's control panel, if that server has one.

    This is the single place that updates the panel, so the Now Playing
    embed and the buttons always change together.
    """
    if guild is None:
        return

    view = control_panels.get(guild.id)
    if view is None:
        return

    view.refresh_state(guild)
    embed = build_now_playing_embed(guild)
    message = panel_messages.get(guild.id)
    if message is None:
        return

    try:
        await message.edit(embed=embed, view=view)
    except discord.NotFound:
        # The panel was deleted, so forget it and allow /panel to make a new one.
        panel_messages.pop(guild.id, None)
        control_panels.pop(guild.id, None)
    except discord.HTTPException as error:
        print(f"Could not update the control panel: {error}")


async def ensure_control_panel(
    guild: discord.Guild,
    channel: Messageable | None,
) -> None:
    """Update a guild's panel, or create one in `channel` if there is none.

    Playback calls this whenever a new song starts. An existing panel message
    is edited in place, so no second panel is created. If the bot forgot its
    panel (for example after a restart) or the old message was deleted, a
    replacement panel is sent to the channel the song was requested in.
    """
    view = control_panels.get(guild.id)
    if view is not None and guild.id in panel_messages:
        await update_control_panel(guild)

        # If the panel survived the update, we are done. If its message was
        # deleted, update_control_panel forgot it and we send a new one below.
        if guild.id in control_panels:
            return

    if channel is None:
        return

    view = PlaybackControls(guild.id)
    view.refresh_state(guild)
    try:
        message = await channel.send(
            "Use these buttons to control playback.",
            embed=build_now_playing_embed(guild),
            view=view,
        )
    except discord.HTTPException as error:
        print(f"Could not send a new control panel: {error}")
        return

    panel_messages[guild.id] = message
    control_panels[guild.id] = view
    bot.add_view(view, message_id=message.id)


async def call_playback_command(
    command: object,
    interaction: discord.Interaction,
) -> None:
    """Run the function behind an existing playback slash command."""
    callback = getattr(command, "callback", command)
    await callback(interaction)


@bot.tree.command(
    name="panel",
    description="Show buttons for controlling playback.",
    guild=GUILD,
)
async def panel(interaction: discord.Interaction) -> None:
    """Create or reuse the single playback control panel for this server."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "`/panel` only works in a server.",
            ephemeral=True,
        )
        return

    view = control_panels.get(guild.id)
    message = panel_messages.get(guild.id)
    if view is not None and message is not None:
        # There is already one panel for this server, so refresh it instead of
        # creating a second one.
        view.refresh_state(guild)
        embed = build_now_playing_embed(guild)
        try:
            await message.edit(embed=embed, view=view)
        except discord.NotFound:
            # The panel message was deleted, so forget it and fall through to
            # create a fresh panel below.
            panel_messages.pop(guild.id, None)
            control_panels.pop(guild.id, None)
        except discord.HTTPException as error:
            print(f"Could not reuse the existing control panel: {error}")
            return
        else:
            await interaction.response.send_message(
                "The playback controls are already available above.",
                ephemeral=True,
            )
            return

    view = PlaybackControls(guild.id)
    view.refresh_state(guild)
    await interaction.response.send_message(
        "Use these buttons to control playback.",
        embed=build_now_playing_embed(guild),
        view=view,
    )

    try:
        message = await interaction.original_response()
    except discord.HTTPException as error:
        print(f"Could not remember the new control panel: {error}")
        return

    panel_messages[guild.id] = message
    control_panels[guild.id] = view
    bot.add_view(view, message_id=message.id)


if __name__ == "__main__":
    # The token is only handed to Discord here, it is never printed.
    bot.run(TOKEN)

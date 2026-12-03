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
- /play also accepts Spotify track links: the track is looked up in the
  Spotify Web API (needs SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in
  .env) and the matching YouTube video is played instead
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp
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
    # Set when the song came from a Spotify link. The audio always comes from
    # the matched YouTube video; these fields only describe the Spotify track.
    spotify_url: str | None = None
    spotify_title: str | None = None
    spotify_artist: str | None = None
    spotify_album: str | None = None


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


class SpotifyError(Exception):
    """A Spotify link could not be turned into a playable YouTube video."""


# Free credentials for the official Spotify Web API. They are read from .env
# and are never printed or logged.
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_TRACK_API_URL = "https://api.spotify.com/v1/tracks/{id}"

SPOTIFY_SETUP_HELP = (
    "Spotify support needs free Spotify developer credentials. Create an app "
    "at https://developer.spotify.com/dashboard (any name, Web API API), then "
    "add these two lines to the .env file next to bot.py and restart the bot: "
    "SPOTIFY_CLIENT_ID=your_client_id and SPOTIFY_CLIENT_SECRET=your_secret."
)

# How many YouTube search results to look at, and words that usually mean a
# result is not the standard studio recording.
YT_SEARCH_RESULTS = 5
UNWANTED_YT_WORDS = (
    "live",
    "cover",
    "remix",
    "instrumental",
    "karaoke",
    "sped up",
    "slowed",
    "reverb",
    "nightcore",
    "8d audio",
)


def is_spotify_url(url: str) -> bool:
    """Return True for any Spotify link or spotify: URI."""
    if url.startswith("spotify:"):
        return True

    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return parsed.scheme in ("http", "https") and host == "open.spotify.com"


def get_spotify_track_id(url: str) -> str | None:
    """Return the track ID from a Spotify track link, or None for other links."""
    if url.startswith("spotify:"):
        parts = url.split(":")
        if len(parts) >= 3 and parts[1] == "track":
            return parts[2] or None
        return None

    path_parts = [part for part in urlparse(url).path.split("/") if part]
    if len(path_parts) >= 2 and path_parts[0] == "track":
        return path_parts[1] or None
    return None


async def fetch_spotify_track(track_id: str) -> dict:
    """Ask the official Spotify Web API about one track.

    The Client Credentials flow uses the app's own credentials (no user
    login), which is enough for public track metadata.
    """
    if not (SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET):
        raise SpotifyError(SPOTIFY_SETUP_HELP)

    try:
        async with aiohttp.ClientSession() as session:
            auth = aiohttp.BasicAuth(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET)
            async with session.post(
                SPOTIFY_TOKEN_URL,
                data={"grant_type": "client_credentials"},
                auth=auth,
            ) as response:
                if response.status != 200:
                    raise SpotifyError(
                        "Spotify rejected the credentials "
                        f"(HTTP {response.status}). Check "
                        "SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET."
                    )
                token = (await response.json()).get("access_token")

            if not token:
                raise SpotifyError("Spotify did not return an access token.")

            async with session.get(
                SPOTIFY_TRACK_API_URL.format(id=track_id),
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status == 404:
                    raise SpotifyError("That Spotify track does not exist.")
                if response.status != 200:
                    raise SpotifyError(
                        f"Spotify returned an error (HTTP {response.status})."
                    )
                data = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise SpotifyError(f"Could not reach Spotify: {error}") from error

    return {
        "title": data.get("name") or "Unknown title",
        "artists": ", ".join(
            artist.get("name") or "" for artist in data.get("artists", [])
        ).strip(", ") or "Unknown artist",
        "album": (data.get("album") or {}).get("name"),
        "duration_ms": data.get("duration_ms"),
        "spotify_url": data.get("external_urls", {}).get("spotify"),
    }


async def search_youtube(query: str) -> list[dict]:
    """Search YouTube with yt-dlp and return the result entries.

    Like the other yt-dlp work, this blocks, so it runs in a thread.
    """
    def run_search() -> list[dict]:
        with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:
            info = ydl.extract_info(f"ytsearch{YT_SEARCH_RESULTS}:{query}", download=False)
        return list((info or {}).get("entries") or [])

    return await asyncio.to_thread(run_search)


def pick_youtube_match(entries: list[dict], duration_ms: int | None) -> dict | None:
    """Choose the result most likely to be the official studio recording.

    Results whose title mentions live, cover, remix and similar are skipped
    when cleaner results exist. The official recording usually lasts about
    as long as the Spotify track, so the closest duration wins.
    """
    candidates = [entry for entry in entries if entry and entry.get("id")]
    if not candidates:
        return None

    clean = [
        entry
        for entry in candidates
        if not any(
            word in (entry.get("title") or "").lower()
            for word in UNWANTED_YT_WORDS
        )
    ]
    pool = clean or candidates

    if duration_ms:
        target = duration_ms / 1000

        def duration_difference(entry: dict) -> float:
            duration = entry.get("duration")
            # Unknown durations sort after every known one.
            return abs(duration - target) if duration else 10 ** 9

        pool = sorted(pool, key=duration_difference)

    return pool[0]


async def resolve_spotify_track(spotify_url: str) -> dict:
    """Turn a Spotify track link into a playable YouTube video.

    Spotify is only a source of track metadata; the audio comes from the
    matched YouTube video, played by the existing YouTube playback system.
    """
    track_id = get_spotify_track_id(spotify_url)
    if track_id is None:
        raise SpotifyError(
            "Only individual Spotify track links are supported - albums, "
            "playlists and podcasts are not."
        )

    track = await fetch_spotify_track(track_id)
    query = f"{track['artists']} {track['title']}"
    entries = await search_youtube(query)
    match = pick_youtube_match(entries, track["duration_ms"])
    if match is None:
        raise SpotifyError(
            f'I could not find "{track["title"]}" on YouTube. Try playing it '
            "with a YouTube link instead."
        )

    return {
        "youtube_url": f"https://www.youtube.com/watch?v={match['id']}",
        "spotify_url": track["spotify_url"] or spotify_url,
        "spotify_title": track["title"],
        "spotify_artist": track["artists"],
        "spotify_album": track["album"],
    }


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
        await update_control_panel(
            guild,
            next_song.channel or finished_song.channel,
            create_if_missing=True,
        )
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
        # Spotify-sourced songs show their Spotify link, which is what the
        # user originally asked to play.
        lines.append(f"- {now_playing.spotify_url or now_playing.url}")
        lines.append("")

    if queue_list:
        lines.append("**Up next:**")
        for idx, song in enumerate(queue_list, start=1):
            lines.append(f"{idx}. {song.spotify_url or song.url}")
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

        # The panel now shows the song that is playing, so only the skip
        # event itself needs a reply here.
        await interaction.followup.send("Skipped.")
        await update_control_panel(
            guild,
            next_song.channel or interaction.channel,
            create_if_missing=True,
            interaction=interaction,
        )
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
        await update_control_panel(
            guild,
            previous_song.channel or interaction.channel,
            create_if_missing=True,
            interaction=interaction,
        )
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

    # Reject anything that is clearly not a supported link before doing work.
    if not is_youtube_url(url) and not is_spotify_url(url):
        await interaction.response.send_message(
            "That does not look like a YouTube or Spotify link. Please paste a "
            "full URL, for example `https://www.youtube.com/watch?v=dQw4w9WgXcQ` "
            "or `https://open.spotify.com/track/...`."
        )
        return

    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel before you can use `/play`."
        )
        return

    # Spotify links cannot be played directly: the track is looked up in the
    # Spotify Web API and replaced with the matching YouTube video first.
    # The audio itself always comes from YouTube.
    spotify_track: dict | None = None
    if is_spotify_url(url):
        # Looking up Spotify and searching YouTube takes a few seconds, so
        # answer the command now and send the real result afterwards.
        await interaction.response.defer()
        try:
            spotify_track = await resolve_spotify_track(url)
        except (SpotifyError, yt_dlp.utils.YoutubeDLError, ValueError) as error:
            await interaction.followup.send(
                f"I could not play that Spotify track: {error}"
            )
            return
        url = spotify_track["youtube_url"]

    # Everything except youtube_url describes the Spotify track and is stored
    # on the Song so the Now Playing embed can show it.
    spotify_fields = {
        key: value
        for key, value in (spotify_track or {}).items()
        if key != "youtube_url"
    }

    # If something is already playing (or paused), add this URL to the queue
    # instead of rejecting it. Queue position 1 is the next song to play.
    voice_client = guild.voice_client
    if voice_client is not None and (
        voice_client.is_playing() or voice_client.is_paused()
    ):
        queue = song_queues.setdefault(guild.id, [])
        queue.append(Song(url=url, channel=interaction.channel, **spotify_fields))
        queued_reply = f"Added the song to the queue at position {len(queue)}."
        if interaction.response.is_done():
            await interaction.followup.send(queued_reply, ephemeral=True)
        else:
            await interaction.response.send_message(queued_reply, ephemeral=True)
        return

    channel = voice_state.channel

    # Fetching the audio stream takes a few seconds, so answer the command now
    # and send the real result afterwards with interaction.followup.
    if not interaction.response.is_done():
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
        **spotify_fields,
    )
    try:
        start_playback(guild, voice_client, info["url"], song)
    except Exception as error:
        await interaction.followup.send(f"I could not play that audio: {error}")
        return

    await interaction.followup.send("Playing the requested URL")
    await update_control_panel(
        guild,
        interaction.channel,
        create_if_missing=True,
        interaction=interaction,
    )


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


# The bot remembers one panel message, one view, and one lock per server.
panel_messages: dict[int, discord.Message] = {}
control_panels: dict[int, PlaybackControls] = {}
panel_locks: dict[int, asyncio.Lock] = {}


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

        description = status
        if song.spotify_url:
            # The song came from Spotify: keep the track's own link visible.
            spotify_line = f"🎵 [{song.spotify_title or 'Spotify track'}]({song.spotify_url})"
            if song.spotify_artist:
                spotify_line += f" — {song.spotify_artist}"
            description += f"\n{spotify_line}"

        embed = discord.Embed(title=title, url=song.url, description=description)
        embed.set_author(name="Now Playing")
        if song.thumbnail_url:
            embed.set_thumbnail(url=song.thumbnail_url)
        return embed

    return discord.Embed(
        title="Nothing Playing",
        description="Add more songs with /play.",
    )


def get_panel_lock(guild_id: int) -> asyncio.Lock:
    """Return the per-server lock that serializes panel updates and creation."""
    lock = panel_locks.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        panel_locks[guild_id] = lock
    return lock


def clear_control_panel(guild_id: int) -> None:
    """Forget a server's stored panel message and stop its old button view."""
    panel_messages.pop(guild_id, None)
    old_view = control_panels.pop(guild_id, None)
    if old_view is not None:
        old_view.stop()


def is_unrecoverable_panel_error(error: discord.HTTPException) -> bool:
    """Return True if a stored panel message can no longer be edited.

    - NotFound (404): the panel message or its channel was deleted.
    - Forbidden (403): the bot no longer has permission to access/edit it.
    - Invalid Webhook Token (HTTP 401 or Discord code 50027): an interaction
      panel message expired after Discord's 15-minute webhook window.
    """
    if isinstance(error, (discord.NotFound, discord.Forbidden)):
        return True
    return error.status == 401 or error.code == 50027


async def send_control_panel_message(
    guild: discord.Guild,
    channel: Messageable | None,
    embed: discord.Embed,
    view: PlaybackControls,
    interaction: discord.Interaction | None = None,
) -> discord.Message | None:
    """Send a new panel message to `channel`, falling back to `interaction`.

    Sending directly to the text channel is preferred because regular bot
    messages can be edited indefinitely. If the bot cannot send directly to
    that channel (for example missing Send Messages permission), falling back
    to the active slash-command interaction still delivers the panel.
    """
    content = "Control Panel"

    # Never post a guild's panel into a channel belonging to another guild.
    channel_guild = getattr(channel, "guild", None)
    if channel is not None and (
        channel_guild is None or channel_guild.id == guild.id
    ):
        try:
            return await channel.send(content, embed=embed, view=view)
        except discord.HTTPException as error:
            print(f"Could not send a new control panel to the channel: {error}")

    if interaction is None:
        return None

    interaction_guild = getattr(interaction, "guild", None)
    if interaction_guild is not None and interaction_guild.id != guild.id:
        return None

    try:
        if interaction.response.is_done():
            return await interaction.followup.send(
                content,
                embed=embed,
                view=view,
                wait=True,
            )
        await interaction.response.send_message(
            content,
            embed=embed,
            view=view,
        )
        return await interaction.original_response()
    except discord.HTTPException as error:
        print(f"Could not send a new control panel via interaction: {error}")
        return None


async def update_control_panel(
    guild: discord.Guild | None,
    channel: Messageable | None = None,
    *,
    create_if_missing: bool = False,
    interaction: discord.Interaction | None = None,
) -> str:
    """Edit a server's control panel in place, or create one when requested.

    This is the single panel lifecycle function used by playback events and
    `/panel`. A per-server lock keeps concurrent playback events from creating
    duplicate panels, and deleted, inaccessible, or expired panel messages are
    cleared so a replacement can be created cleanly.

    Returns one of: `"updated"`, `"created"`, or `"none"`.
    """
    if guild is None:
        return "none"

    async with get_panel_lock(guild.id):
        view = control_panels.get(guild.id)
        message = panel_messages.get(guild.id)

        # If only half of the stored panel state exists, discard it so we do
        # not treat a broken reference as an active panel.
        if (view is None) != (message is None):
            clear_control_panel(guild.id)
            view = None
            message = None

        if view is not None and message is not None:
            view.refresh_state(guild)
            embed = build_now_playing_embed(guild)
            try:
                await message.edit(embed=embed, view=view)
            except discord.HTTPException as error:
                if is_unrecoverable_panel_error(error):
                    clear_control_panel(guild.id)
                else:
                    print(f"Could not update the control panel: {error}")
                    return "none"
            else:
                return "updated"

        if not create_if_missing:
            return "none"

        target_channel = channel
        if target_channel is None:
            current_song = current_songs.get(guild.id)
            if current_song is not None:
                target_channel = current_song.channel

        view = PlaybackControls(guild.id)
        view.refresh_state(guild)
        embed = build_now_playing_embed(guild)

        message = await send_control_panel_message(
            guild,
            target_channel,
            embed,
            view,
            interaction=interaction,
        )
        if message is None:
            view.stop()
            return "none"

        panel_messages[guild.id] = message
        control_panels[guild.id] = view
        bot.add_view(view, message_id=message.id)
        return "created"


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

    status = await update_control_panel(
        guild,
        interaction.channel,
        create_if_missing=True,
        interaction=interaction,
    )

    # If the panel itself was sent as the interaction response (fallback when
    # channel.send is unavailable), the interaction is already answered.
    if interaction.response.is_done():
        return

    if status == "updated":
        await interaction.response.send_message(
            "The playback controls are already available above.",
            ephemeral=True,
        )
    elif status == "created":
        await interaction.response.send_message(
            "Playback controls created.",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            "I could not show the playback controls right now.",
            ephemeral=True,
        )


if __name__ == "__main__":
    # The token is only handed to Discord here, it is never printed.
    bot.run(TOKEN)

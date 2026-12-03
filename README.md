# Discord Music Bot

A beginner-friendly Python Discord music bot built with `discord.py`, `yt-dlp`, and `FFmpeg`. It plays audio from YouTube links as well as Spotify tracks and playlists (by resolving Spotify track metadata to matching YouTube audio).

## Features

- **YouTube playback** via `yt-dlp` and `FFmpeg`
- **Spotify track & playlist support** through `/play` (metadata via the official Spotify Web API, audio via YouTube)
  - Fast playlist startup: plays the first track right away and resolves remaining tracks concurrently in the background
  - In-memory YouTube search cache for faster repeat playback
  - Gracefully skips unavailable tracks and non-track items (such as podcast episodes)
- **Queue & history management** (`/queue`, `/skip`, `/previous`, `/pause`, `/resume`, `/stop`)
- **Automatic Now Playing control panel** with song title, thumbnail, clickable link, and interactive **Previous**, **Pause/Resume**, **Stop**, and **Skip** buttons that stay at the bottom of the channel during active playback

## Slash Commands

| Command | Description |
| --- | --- |
| `/ping` | Check whether the bot is online |
| `/join` | Join your current voice channel |
| `/leave` | Disconnect from the voice channel |
| `/play <url>` | Play or queue a YouTube URL, Spotify track URL, or Spotify playlist URL |
| `/queue` | Show the current song and upcoming queue |
| `/pause` | Pause playback |
| `/resume` | Resume paused playback |
| `/skip` | Skip to the next song in the queue |
| `/previous` | Play the previously played song |
| `/stop` | Stop playback and clear the queue |
| `/panel` | Show or reuse the interactive playback control panel |

## Requirements

- Python 3.11+
- [FFmpeg](https://ffmpeg.org/) installed and available on your `PATH`
- A Discord bot application with the `bot` and `applications.commands` scopes (permissions: Connect, Speak, Send Messages, Embed Links)
- *(Optional)* A Spotify Developer app for Spotify track/playlist links

## Setup

1. **Clone the repository and create a virtual environment:**

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Create your `.env` file from the template:**

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and fill in your values:
   - `DISCORD_TOKEN` — your bot token from the [Discord Developer Portal](https://discord.com/developers/applications)
   - `GUILD_ID` — your Discord server's numeric ID (used for instant slash-command registration)
   - `SPOTIFY_CLIENT_ID` & `SPOTIFY_CLIENT_SECRET` *(optional, for Spotify tracks)* — from the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
   - `SPOTIFY_REFRESH_TOKEN` *(optional, for Spotify playlists)* — see below

3. **Generate `SPOTIFY_REFRESH_TOKEN` (only needed for Spotify playlists):**

   Spotify's Web API requires a user OAuth token (not just Client Credentials) to read playlist items, and in Development Mode restricts playlist access to playlists owned by or collaborated on by the authorized Spotify account.

   Add a Redirect URI (for example `http://localhost:3000/callback`) in your Spotify app settings, then run:

   ```bash
   .venv/bin/python get_spotify_token.py
   ```

   Follow the prompts and paste the printed `SPOTIFY_REFRESH_TOKEN=...` line into your `.env` file.

## Running the Bot

```bash
.venv/bin/python bot.py
```

## Running Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Project Structure

- `bot.py` — Discord bot, slash commands, playback/queue state, Now Playing panel, and Spotify/YouTube resolution
- `get_spotify_token.py` — One-time helper script to exchange a Spotify OAuth code for a refresh token
- `tests/` — Unit tests for the control panel lifecycle and Spotify playlist handling
- `.env.example` — Environment variable template (`.env` is gitignored and never committed)

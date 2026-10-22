"""Discord music bot - starting point.

This file only sets up the basics for now:
- reads the bot token and the server (guild) ID from a .env file
- registers the /ping, /join and /leave slash commands to that one server
  so they show up instantly

Music features will be added later.
"""

import asyncio
import os
import sys

import discord
from discord import app_commands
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

    try:
        await voice_client.disconnect()
    except discord.ClientException as error:
        await interaction.response.send_message(f"I could not leave that voice channel: {error}")
        return

    await interaction.response.send_message(f"Left **{channel_name}**.")


if __name__ == "__main__":
    # The token is only handed to Discord here, it is never printed.
    bot.run(TOKEN)

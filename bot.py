"""Discord music bot - starting point.

This file only sets up the basics for now:
- reads the bot token and the server (guild) ID from a .env file
- registers a /ping slash command to that one server so it shows up instantly

Music features will be added later.
"""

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


if __name__ == "__main__":
    # The token is only handed to Discord here, it is never printed.
    bot.run(TOKEN)

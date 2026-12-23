"""Discord: trade messages through the webhook, and /status /pause /resume /kill /help locked to one server."""
import asyncio
import logging
import threading

import discord
import requests
from discord import app_commands

from store import Store

log = logging.getLogger("bot")


def webhook_notifier(url):
    def notify(text):
        log.info("%s", text.replace("\n", " | "))
        try:
            requests.post(url, json={"content": text[:1900]}, timeout=10).raise_for_status()
        except requests.RequestException as e:
            log.warning("Discord message failed: %s", type(e).__name__)  # the URL is a secret, so not the full error
    return notify


def pick_guild(guilds, wanted=None):
    """The one server to obey. Raises with a question when that is unclear. guilds: [(id, name)]"""
    if wanted:
        guilds = [g for g in guilds if str(g[0]) == str(wanted).strip()]
    if len(guilds) == 1:
        return guilds[0][0]
    if not guilds:
        raise RuntimeError("The Discord bot is not in the expected server.")
    listing = ", ".join(f"{name} = {gid}" for gid, name in guilds)
    raise RuntimeError(f"The Discord bot is in several servers. Which one should control it? "
                       f"Set DISCORD_GUILD_ID in .env to one of: {listing}")


def allowed(guild_id, locked_id):
    """False for DMs (no guild), for other servers, and before the lock is known."""
    return locked_id is not None and guild_id == locked_id


class LockedTree(app_commands.CommandTree):
    locked_id = None

    async def interaction_check(self, interaction):
        return allowed(interaction.guild_id, self.locked_id)


class Commands:
    """Runs the Discord client in its own thread. Commands only set flags; the trading thread acts on them."""

    def __init__(self, token, guild_id, status_text, wake, db_path):
        self.token, self.wanted, self.status_text = token, guild_id, status_text
        self.wake, self.db_path = wake, db_path
        self.ready, self.error = threading.Event(), None
        self.client = discord.Client(intents=discord.Intents.default())
        self.tree = LockedTree(self.client)
        self.client.event(self.on_ready)

    async def on_ready(self):
        if self.tree.locked_id is None:
            try:
                self.tree.locked_id = pick_guild([(g.id, g.name) for g in self.client.guilds], self.wanted)
            except RuntimeError as e:
                self.error = str(e)
                self.ready.set()
                await self.client.close()
                return
            guild = discord.Object(self.tree.locked_id)
            self._register(guild)
            await self.tree.sync(guild=guild)
            await self.tree.sync()  # removes the old bot's global commands
            log.info("Discord ready, locked to server %s", self.tree.locked_id)
        self.ready.set()

    def _register(self, guild):
        def flag(name, value):
            Store(self.db_path).set_flag(name, value)
            self.wake.set()

        @self.tree.command(name="status", description="Balance, round, open trade and results", guild=guild)
        async def status(i):
            await i.response.send_message(self.status_text(Store(self.db_path)))

        @self.tree.command(name="pause", description="Stop opening trades; an open trade is still managed", guild=guild)
        async def pause(i):
            flag("paused", "1")
            await i.response.send_message("Paused. No new trades until /resume.")

        @self.tree.command(name="resume", description="Allow new trades again", guild=guild)
        async def resume(i):
            flag("paused", "")
            await i.response.send_message("Resumed.")

        @self.tree.command(name="kill", description="Close the open position and stop the bot", guild=guild)
        async def kill(i):
            flag("kill", "1")
            await i.response.send_message("Kill received. Closing any open position, then stopping.")

        @self.tree.command(name="help", description="List the commands", guild=guild)
        async def help_(i):
            await i.response.send_message("\n".join(
                f"/{c.name}: {c.description}" for c in self.tree.get_commands(guild=guild)))

    def _run(self):
        try:
            asyncio.run(self.client.start(self.token))
        except discord.LoginFailure:
            self.error = "Discord rejected DISCORD_BOT_TOKEN."
        except Exception as e:
            self.error = self.error or f"Discord stopped: {type(e).__name__}"
        if self.error:
            log.error("%s", self.error)
        self.ready.set()

    def start(self):
        threading.Thread(target=self._run, name="discord", daemon=True).start()

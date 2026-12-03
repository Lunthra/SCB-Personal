"""Serie's lightweight fun commands: anonymous send and time capsules.

Requires only discord.py.  Load this extension from bot.py with:
    await bot.load_extension("fun")

Time-capsule database location:
    SERIE_DB_PATH environment variable, if set; otherwise fun.db beside this file.

For Railway, mount a persistent volume (for example at /data) and set:
    SERIE_DB_PATH=/data/fun.db
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks


# Keep this aligned with the server ID used in the existing bot.py.
GUILD_ID = 1459779308884197588
LOCAL_TIMEZONE = ZoneInfo("Asia/Kolkata")
MESSAGE_LIMIT = 2000
SCHEDULER_INTERVAL_SECONDS = 30
MAX_DELIVERIES_PER_CHECK = 20

_DEFAULT_DB_PATH = Path(__file__).resolve().parent / "fun.db"
DB_PATH = Path(os.getenv("SERIE_DB_PATH", str(_DEFAULT_DB_PATH))).expanduser()


def _connect() -> sqlite3.Connection:
    """Open the small local SQLite database."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def _initialize_database() -> None:
    """Create the time-capsule table without touching existing bot databases."""
    with _connect() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS time_capsules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                deliver_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_time_capsules_due "
            "ON time_capsules(status, deliver_at)"
        )


def _set_capsule_status(capsule_id: int, status: str) -> None:
    with _connect() as connection:
        connection.execute(
            "UPDATE time_capsules SET status = ? WHERE id = ?",
            (status, capsule_id),
        )


def _parse_delivery_datetime(date_text: str, time_text: str) -> datetime:
    """Parse YYYY-MM-DD and HH:MM as an Asia/Kolkata local time."""
    try:
        naive = datetime.strptime(
            f"{date_text.strip()} {time_text.strip()}",
            "%Y-%m-%d %H:%M",
        )
    except ValueError as error:
        raise ValueError(
            "Use date `YYYY-MM-DD` and time `HH:MM` (24-hour format)."
        ) from error

    return naive.replace(tzinfo=LOCAL_TIMEZONE)


async def _resolve_text_channel(
    bot: commands.Bot,
    guild: discord.Guild,
    channel_id: int,
) -> Optional[discord.TextChannel]:
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    if isinstance(channel, discord.TextChannel) and channel.guild.id == guild.id:
        return channel
    return None


class MessageModal(discord.ui.Modal):
    """Private multiline composer used by /send and /timecapsule."""

    def __init__(
        self,
        *,
        cog: "Fun",
        mode: str,
        destination_channel_id: int,
        delivery_at: Optional[datetime] = None,
    ) -> None:
        title = "Send anonymously" if mode == "send" else "Create a time capsule"
        super().__init__(title=title, timeout=300)
        self.cog = cog
        self.mode = mode
        self.destination_channel_id = destination_channel_id
        self.delivery_at = delivery_at

        self.message_input = discord.ui.TextInput(
            label="Message",
            placeholder="Write your message here...",
            style=discord.TextStyle.paragraph,
            required=True,
            min_length=1,
            max_length=MESSAGE_LIMIT,
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        message = str(self.message_input.value).strip()

        if not message:
            await interaction.response.send_message(
                "Please enter a message first.", ephemeral=True
            )
            return

        if len(message) > MESSAGE_LIMIT:
            await interaction.response.send_message(
                f"Discord messages can contain at most {MESSAGE_LIMIT} characters.",
                ephemeral=True,
            )
            return

        if self.mode == "send":
            await self.cog.publish_anonymous_message(
                interaction,
                self.destination_channel_id,
                message,
            )
            return

        if self.delivery_at is None:
            await interaction.response.send_message(
                "The delivery time was not set. Please run the command again.",
                ephemeral=True,
            )
            return

        # Re-check at submission time; the user may have spent several minutes
        # writing the message after opening the modal.
        now = datetime.now(LOCAL_TIMEZONE)
        if self.delivery_at <= now:
            await interaction.response.send_message(
                "That delivery time has already passed. Please choose a future time.",
                ephemeral=True,
            )
            return

        await self.cog.save_time_capsule(
            interaction,
            self.destination_channel_id,
            message,
            self.delivery_at,
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
    ) -> None:
        print(f"Serie message modal error: {error!r}")
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Something went wrong while processing your message. Please try again.",
                ephemeral=True,
            )


class Fun(commands.Cog):
    """The small, self-contained command collection for Serie."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        _initialize_database()
        if not self.time_capsule_scheduler.is_running():
            self.time_capsule_scheduler.start()
        print(f"Serie fun commands loaded. Time-capsule database: {DB_PATH}")

    def cog_unload(self) -> None:
        self.time_capsule_scheduler.cancel()

    def _valid_guild(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and interaction.guild.id == GUILD_ID

    async def publish_anonymous_message(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        message: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send(
                "This command can only be used in the server.", ephemeral=True
            )
            return

        channel = await _resolve_text_channel(self.bot, guild, channel_id)
        if channel is None:
            await interaction.followup.send(
                "I couldn't access that text channel. Check the channel and my permissions.",
                ephemeral=True,
            )
            return

        permissions = channel.permissions_for(guild.me)
        if not permissions.send_messages:
            await interaction.followup.send(
                "I don't have permission to send messages in that channel.",
                ephemeral=True,
            )
            return

        try:
            # No author attribution is added. Disable user/role/everyone pings
            # while preserving links, GIF previews and custom emoji markup.
            await channel.send(
                content=message,
                allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=False,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "I don't have permission to send a message there.", ephemeral=True
            )
            return
        except discord.HTTPException as error:
            print(f"Serie /send failed: {error}")
            await interaction.followup.send(
                "Discord couldn't send that message. Please try again.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"Your message was sent to {channel.mention}.", ephemeral=True
        )

    async def save_time_capsule(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        message: str,
        delivery_at: datetime,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send(
                "This command can only be used in the server.", ephemeral=True
            )
            return

        channel = await _resolve_text_channel(self.bot, guild, channel_id)
        if channel is None:
            await interaction.followup.send(
                "I couldn't access that text channel. Check the channel and my permissions.",
                ephemeral=True,
            )
            return

        if not channel.permissions_for(guild.me).send_messages:
            await interaction.followup.send(
                "I don't have permission to send messages in that channel.",
                ephemeral=True,
            )
            return

        delivery_timestamp = delivery_at.astimezone(timezone.utc).timestamp()
        created_timestamp = datetime.now(timezone.utc).timestamp()

        try:
            with _connect() as connection:
                connection.execute(
                    """
                    INSERT INTO time_capsules (
                        guild_id, channel_id, message, deliver_at, status, created_at
                    ) VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        guild.id,
                        channel.id,
                        message,
                        delivery_timestamp,
                        created_timestamp,
                    ),
                )
        except sqlite3.Error as error:
            print(f"Serie time-capsule database error: {error}")
            await interaction.followup.send(
                "I couldn't save your time capsule. Please try again later.",
                ephemeral=True,
            )
            return

        local_time = delivery_at.strftime("%d %B %Y at %I:%M %p IST")
        await interaction.followup.send(
            "Your time capsule has been sealed.\n"
            f"**Delivery:** {local_time}\n"
            f"**Destination:** {channel.mention}",
            ephemeral=True,
        )

    @app_commands.command(
        name="send",
        description="Send an anonymous message through Serie.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        channel="Where Serie should send the message. Defaults to this channel."
    )
    async def send(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not self._valid_guild(interaction):
            await interaction.response.send_message(
                "This command is only available in the configured server.",
                ephemeral=True,
            )
            return

        destination_id = channel.id if channel is not None else interaction.channel_id
        if destination_id is None:
            await interaction.response.send_message(
                "I couldn't determine the destination channel.", ephemeral=True
            )
            return

        await interaction.response.send_modal(
            MessageModal(
                cog=self,
                mode="send",
                destination_channel_id=destination_id,
            )
        )

    @app_commands.command(
        name="timecapsule",
        description="Seal a message for Serie to deliver in the future.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        date="Delivery date in YYYY-MM-DD format (India time).",
        time="Delivery time in 24-hour HH:MM format (India time).",
        channel="Where Serie should deliver it. Defaults to this channel.",
    )
    async def timecapsule(
        self,
        interaction: discord.Interaction,
        date: str,
        time: str,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not self._valid_guild(interaction):
            await interaction.response.send_message(
                "This command is only available in the configured server.",
                ephemeral=True,
            )
            return

        try:
            delivery_at = _parse_delivery_datetime(date, time)
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return

        if delivery_at <= datetime.now(LOCAL_TIMEZONE):
            await interaction.response.send_message(
                "Choose a date and time in the future (India Standard Time).",
                ephemeral=True,
            )
            return

        destination_id = channel.id if channel is not None else interaction.channel_id
        if destination_id is None:
            await interaction.response.send_message(
                "I couldn't determine the destination channel.", ephemeral=True
            )
            return

        await interaction.response.send_modal(
            MessageModal(
                cog=self,
                mode="timecapsule",
                destination_channel_id=destination_id,
                delivery_at=delivery_at,
            )
        )

    @tasks.loop(seconds=SCHEDULER_INTERVAL_SECONDS)
    async def time_capsule_scheduler(self) -> None:
        """Deliver due capsules; runs once every 30 seconds."""
        now_timestamp = datetime.now(timezone.utc).timestamp()

        try:
            with _connect() as connection:
                due_capsules = connection.execute(
                    """
                    SELECT id, guild_id, channel_id, message
                    FROM time_capsules
                    WHERE status = 'pending' AND deliver_at <= ?
                    ORDER BY deliver_at ASC
                    LIMIT ?
                    """,
                    (now_timestamp, MAX_DELIVERIES_PER_CHECK),
                ).fetchall()
        except sqlite3.Error as error:
            print(f"Serie time-capsule database read error: {error}")
            return

        for capsule in due_capsules:
            guild = self.bot.get_guild(int(capsule["guild_id"]))
            if guild is None:
                # Keep it pending; the guild may become available after reconnect.
                continue

            channel = await _resolve_text_channel(
                self.bot, guild, int(capsule["channel_id"])
            )
            if channel is None:
                _set_capsule_status(int(capsule["id"]), "failed")
                print(
                    f"Serie time capsule {capsule['id']} failed: destination channel unavailable."
                )
                continue

            try:
                await channel.send(
                    content=str(capsule["message"]),
                    allowed_mentions=discord.AllowedMentions.none(),
                    suppress_embeds=False,
                )
            except discord.Forbidden:
                _set_capsule_status(int(capsule["id"]), "failed")
                print(
                    f"Serie time capsule {capsule['id']} failed: missing send permission."
                )
            except discord.NotFound:
                _set_capsule_status(int(capsule["id"]), "failed")
            except discord.HTTPException as error:
                # Leave pending so a temporary Discord/API failure is retried.
                print(f"Serie time capsule {capsule['id']} will be retried: {error}")
            else:
                _set_capsule_status(int(capsule["id"]), "sent")
                print(f"Serie delivered time capsule {capsule['id']}.")

    @time_capsule_scheduler.before_loop
    async def before_time_capsule_scheduler(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    """Entry point used by discord.py's extension loader."""
    await bot.add_cog(Fun(bot))

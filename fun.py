"""Serie's lightweight fun commands: anonymous send and time capsules.

Requires only discord.py.

Load from bot.py with:
    await bot.load_extension("fun")

Railway persistence:
    Mount a Railway Volume at /data and set:
        SERIE_DB_PATH=/data/fun.db

The database stores pending time capsules and their creator IDs. Do not put the
 database on an ephemeral filesystem if capsules must survive redeployments.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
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
    """Create the table and safely migrate databases made by earlier versions."""
    with _connect() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS time_capsules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                creator_id INTEGER,
                message TEXT NOT NULL,
                deliver_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL
            )
            """
        )

        # Earlier versions did not store creator_id. Add it without deleting
        # or recreating the existing database.
        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(time_capsules)"
            ).fetchall()
        }
        if "creator_id" not in columns:
            connection.execute(
                "ALTER TABLE time_capsules ADD COLUMN creator_id INTEGER"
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


def _normalize_message_content(content: str) -> str:
    """Convert literal backslash-n markers into line breaks."""
    return content.replace("\\n", "\n").strip()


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


def _member_can_send(
    channel: discord.TextChannel,
    member: discord.Member,
) -> bool:
    """Check the invoking member's effective channel permission.

    This is deliberately independent of the bot's permissions. Even if Serie
    has Administrator, it must not be used to bypass a member's channel access.
    """
    return channel.permissions_for(member).send_messages


def _bot_can_send(
    channel: discord.TextChannel,
    guild: discord.Guild,
) -> bool:
    """Check that Serie itself can actually send in the destination."""
    bot_member = guild.me
    if bot_member is None:
        return False
    return channel.permissions_for(bot_member).send_messages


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
        member = interaction.user

        if guild is None or not isinstance(member, discord.Member):
            await interaction.followup.send(
                "This command can only be used by a server member.",
                ephemeral=True,
            )
            return

        channel = await _resolve_text_channel(self.bot, guild, channel_id)
        if channel is None:
            await interaction.followup.send(
                "I couldn't access that text channel. Check the channel and my permissions.",
                ephemeral=True,
            )
            return

        # Critical security check: check the member, not just the bot.
        if not _member_can_send(channel, member):
            await interaction.followup.send(
                "❌ You don't have permission to send messages in that channel.",
                ephemeral=True,
            )
            return

        if not _bot_can_send(channel, guild):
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
                "I don't have permission to send a message there.",
                ephemeral=True,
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
            f"Your message was sent to {channel.mention}.",
            ephemeral=True,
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
        member = interaction.user

        if guild is None or not isinstance(member, discord.Member):
            await interaction.followup.send(
                "This command can only be used by a server member.",
                ephemeral=True,
            )
            return

        channel = await _resolve_text_channel(self.bot, guild, channel_id)
        if channel is None:
            await interaction.followup.send(
                "I couldn't access that text channel. Check the channel and my permissions.",
                ephemeral=True,
            )
            return

        # Check both the creator's permission and Serie's own ability to deliver.
        if not _member_can_send(channel, member):
            await interaction.followup.send(
                "❌ You don't have permission to send messages in that channel.",
                ephemeral=True,
            )
            return

        if not _bot_can_send(channel, guild):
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
                        guild_id, channel_id, creator_id, message,
                        deliver_at, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        guild.id,
                        channel.id,
                        member.id,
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
        content="Message to send. Use \\n for a line break.",
        channel="Where Serie should send the message. Defaults to this channel.",
    )
    async def send(
        self,
        interaction: discord.Interaction,
        content: app_commands.Range[str, 1, MESSAGE_LIMIT],
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not self._valid_guild(interaction):
            await interaction.response.send_message(
                "This command is only available in the configured server.",
                ephemeral=True,
            )
            return

        message = _normalize_message_content(content)
        if not message:
            await interaction.response.send_message(
                "Please provide a message to send.",
                ephemeral=True,
            )
            return
        if len(message) > MESSAGE_LIMIT:
            await interaction.response.send_message(
                f"Discord messages can contain at most {MESSAGE_LIMIT} characters.",
                ephemeral=True,
            )
            return

        destination_id = (
            channel.id if channel is not None else interaction.channel_id
        )
        if destination_id is None:
            await interaction.response.send_message(
                "I couldn't determine the destination channel.",
                ephemeral=True,
            )
            return

        await self.publish_anonymous_message(
            interaction, destination_id, message
        )

    @app_commands.command(
        name="timecapsule",
        description="Schedule a message for Serie to deliver in the future.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        content="Message to deliver. Use \\n for a line break.",
        date="Delivery date in YYYY-MM-DD format (India time).",
        time="Delivery time in 24-hour HH:MM format (India time).",
        channel="Where Serie should deliver it. Defaults to this channel.",
    )
    async def timecapsule(
        self,
        interaction: discord.Interaction,
        content: app_commands.Range[str, 1, MESSAGE_LIMIT],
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

        message = _normalize_message_content(content)
        if not message:
            await interaction.response.send_message(
                "Please provide a message for the time capsule.",
                ephemeral=True,
            )
            return
        if len(message) > MESSAGE_LIMIT:
            await interaction.response.send_message(
                f"Discord messages can contain at most {MESSAGE_LIMIT} characters.",
                ephemeral=True,
            )
            return

        try:
            delivery_at = _parse_delivery_datetime(date, time)
        except ValueError as error:
            await interaction.response.send_message(
                str(error),
                ephemeral=True,
            )
            return

        if delivery_at <= datetime.now(LOCAL_TIMEZONE):
            await interaction.response.send_message(
                "Choose a date and time in the future (India Standard Time).",
                ephemeral=True,
            )
            return

        destination_id = (
            channel.id if channel is not None else interaction.channel_id
        )
        if destination_id is None:
            await interaction.response.send_message(
                "I couldn't determine the destination channel.",
                ephemeral=True,
            )
            return

        await self.save_time_capsule(
            interaction, destination_id, message, delivery_at
        )

    @tasks.loop(seconds=SCHEDULER_INTERVAL_SECONDS)
    async def time_capsule_scheduler(self) -> None:
        """Deliver due capsules; runs once every 30 seconds."""
        now_timestamp = datetime.now(timezone.utc).timestamp()

        try:
            with _connect() as connection:
                due_capsules = connection.execute(
                    """
                    SELECT id, guild_id, channel_id, creator_id, message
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
            capsule_id = int(capsule["id"])
            guild = self.bot.get_guild(int(capsule["guild_id"]))
            if guild is None:
                # Keep pending; the guild may become available after reconnect.
                continue

            channel = await _resolve_text_channel(
                self.bot, guild, int(capsule["channel_id"])
            )
            if channel is None:
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Serie time capsule {capsule_id} failed: destination channel unavailable."
                )
                continue

            creator_id = capsule["creator_id"]
            if creator_id is None:
                # Legacy rows lack a creator ID, so permission cannot be
                # verified safely. Fail closed rather than bypass permissions.
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Serie time capsule {capsule_id} failed: creator ID missing "
                    "(legacy capsule; permission cannot be verified)."
                )
                continue

            try:
                creator = guild.get_member(int(creator_id))
                if creator is None:
                    creator = await guild.fetch_member(int(creator_id))
            except discord.NotFound:
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Serie time capsule {capsule_id} failed: creator is no longer in the server."
                )
                continue
            except discord.Forbidden:
                # Cannot verify the creator's current permissions. Fail closed.
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Serie time capsule {capsule_id} failed: cannot verify creator membership."
                )
                continue
            except discord.HTTPException as error:
                # Temporary API failure: leave pending and retry next cycle.
                print(
                    f"Serie time capsule {capsule_id} will be retried; "
                    f"could not fetch creator: {error}"
                )
                continue

            # Re-check the creator's CURRENT channel permission at delivery.
            if not _member_can_send(channel, creator):
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Serie time capsule {capsule_id} failed: creator no longer "
                    "has permission to send in the destination channel."
                )
                continue

            # Also ensure Serie itself can deliver the message at that time.
            if not _bot_can_send(channel, guild):
                print(
                    f"Serie time capsule {capsule_id} will be retried: "
                    "Serie currently lacks send permission."
                )
                continue

            try:
                await channel.send(
                    content=str(capsule["message"]),
                    allowed_mentions=discord.AllowedMentions.none(),
                    suppress_embeds=False,
                )
            except discord.Forbidden:
                # Bot permissions may have changed after the permission check.
                print(
                    f"Serie time capsule {capsule_id} will be retried: "
                    "Discord denied Serie's send request."
                )
            except discord.NotFound:
                _set_capsule_status(capsule_id, "failed")
            except discord.HTTPException as error:
                # Leave pending so a temporary Discord/API failure is retried.
                print(
                    f"Serie time capsule {capsule_id} will be retried: {error}"
                )
            else:
                _set_capsule_status(capsule_id, "sent")
                print(f"Serie delivered time capsule {capsule_id}.")

    @time_capsule_scheduler.before_loop
    async def before_time_capsule_scheduler(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    """Entry point used by discord.py's extension loader."""
    await bot.add_cog(Fun(bot))

"""Serie's lightweight fun commands: /send and /timecapsule.

Load this extension from bot.py:
    await bot.load_extension("fun")

Railway persistence:
    Mount a Railway Volume at /data and set:
        SERIE_DB_PATH=/data/fun.db

Discord's native slash-command channel picker does not provide a reliable
thread/forum-post selector. Therefore:
- In a normal text channel, the default destination is that channel.
- In a thread or forum post, the default destination is that exact thread.
- The optional `channel` picker is restricted to ordinary text channels.
- To send to a particular forum post/thread, invoke the command inside it.

Slash-command string options are single-line. Type the literal characters \\n
inside content to create line breaks in the published message.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks


GUILD_ID = 1459779308884197588
LOCAL_TIMEZONE = ZoneInfo("Asia/Kolkata")
MESSAGE_LIMIT = 2000
SEND_AUDIT_RETENTION_SECONDS = 12 * 60 * 60
SEND_AUDIT_DISPLAY_LIMIT = 25


_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")


def _allowed_mentions_for(
    member: discord.Member,
    channel,
    message: str,
) -> discord.AllowedMentions:
    """Allow user pings and only role pings the member may actually use.

    @everyone and @here are always disabled. A role can ping if it is
    mentionable, or if the sender has the effective Mention @everyone,
    @here, and All Roles permission in the destination channel.
    """
    channel_permissions = channel.permissions_for(member)
    can_mention_all_roles = channel_permissions.mention_everyone

    allowed_roles = []
    seen_role_ids = set()

    for match in _ROLE_MENTION_RE.finditer(message):
        role_id = int(match.group(1))
        if role_id in seen_role_ids:
            continue
        seen_role_ids.add(role_id)

        role = member.guild.get_role(role_id)
        if role is None:
            continue

        if role.mentionable or can_mention_all_roles:
            allowed_roles.append(role)

    return discord.AllowedMentions(
        everyone=False,
        users=True,
        roles=allowed_roles,
        replied_user=False,
    )
SCHEDULER_INTERVAL_SECONDS = 30
MAX_DELIVERIES_PER_CHECK = 20

_DEFAULT_DB_PATH = Path(__file__).resolve().parent / "fun.db"
DB_PATH = Path(os.getenv("SERIE_DB_PATH", str(_DEFAULT_DB_PATH))).expanduser()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def _initialize_database() -> None:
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
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS send_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                invocation_channel_id INTEGER,
                destination_channel_id INTEGER NOT NULL,
                destination_channel_name TEXT NOT NULL,
                message_id INTEGER,
                sent_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_send_audit_expiry "
            "ON send_audit(expires_at)"
        )
        _cleanup_expired_send_audit(connection)



def _cleanup_expired_send_audit(connection: sqlite3.Connection | None = None) -> None:
    """Delete send audit rows 12 hours after their individual send time."""
    now = datetime.now(timezone.utc).timestamp()
    if connection is not None:
        connection.execute(
            "DELETE FROM send_audit WHERE expires_at <= ?",
            (now,),
        )
        return

    with _connect() as db:
        db.execute(
            "DELETE FROM send_audit WHERE expires_at <= ?",
            (now,),
        )


def _record_send_audit(
    *,
    guild_id: int,
    user_id: int,
    username: str,
    invocation_channel_id: int | None,
    destination_channel_id: int,
    destination_channel_name: str,
    message_id: int | None,
) -> None:
    """Record successful /send use without storing the message content."""
    sent_at = datetime.now(timezone.utc).timestamp()
    expires_at = sent_at + SEND_AUDIT_RETENTION_SECONDS

    with _connect() as connection:
        _cleanup_expired_send_audit(connection)
        connection.execute(
            """
            INSERT INTO send_audit (
                guild_id, user_id, username,
                invocation_channel_id, destination_channel_id,
                destination_channel_name, message_id, sent_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                username,
                invocation_channel_id,
                destination_channel_id,
                destination_channel_name,
                message_id,
                sent_at,
                expires_at,
            ),
        )


def _set_capsule_status(capsule_id: int, status: str) -> None:
    with _connect() as connection:
        connection.execute(
            "UPDATE time_capsules SET status = ? WHERE id = ?",
            (status, capsule_id),
        )


def _parse_delivery_datetime(date_text: str, time_text: str) -> datetime:
    try:
        naive = datetime.strptime(
            f"{date_text.strip()} {time_text.strip()}",
            "%Y-%m-%d %H:%M",
        )
    except ValueError as error:
        raise ValueError(
            "Use date `YYYY-MM-DD` and time `HH:MM` (24-hour format, IST)."
        ) from error
    return naive.replace(tzinfo=LOCAL_TIMEZONE)


def _normalize_message_content(content: str) -> str:
    return content.replace("\\n", "\n").strip()


async def _fetch_channel_or_thread(
    bot: commands.Bot,
    guild: discord.Guild,
    channel_id: int,
):
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    if getattr(channel, "guild", None) is None or channel.guild.id != guild.id:
        return None

    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        return channel

    # ForumChannel is a parent container, not a message destination.
    return None


def _is_thread(channel) -> bool:
    return isinstance(channel, discord.Thread)


def _channel_is_archived_or_locked(channel) -> bool:
    return isinstance(channel, discord.Thread) and (
        channel.archived or channel.locked
    )


def _member_can_send(channel, member: discord.Member) -> bool:
    """Check the invoking member's effective permission, not the bot's."""
    permissions = channel.permissions_for(member)

    if not permissions.view_channel:
        return False

    if isinstance(channel, discord.Thread):
        if channel.is_private():
            # A private thread requires membership as well as permissions.
            if channel.get_member(member.id) is None:
                return False
        return permissions.send_messages_in_threads

    return permissions.send_messages


def _bot_can_send(channel, guild: discord.Guild) -> bool:
    bot_member = guild.me
    if bot_member is None:
        return False

    permissions = channel.permissions_for(bot_member)
    if not permissions.view_channel:
        return False

    if isinstance(channel, discord.Thread):
        return permissions.send_messages_in_threads

    return permissions.send_messages


async def _private_thread_member_check(
    thread: discord.Thread,
    member_id: int,
) -> bool:
    """Check private-thread membership, fetching it if not cached."""
    if not thread.is_private():
        return True

    if thread.get_member(member_id) is not None:
        return True

    try:
        await thread.fetch_member(member_id)
        return True
    except discord.NotFound:
        return False
    except discord.Forbidden:
        # Fail closed: membership could not be verified.
        return False
    except discord.HTTPException:
        # Treat transient API failure separately at delivery.
        raise


class Fun(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        _initialize_database()
        if not self.time_capsule_scheduler.is_running():
            self.time_capsule_scheduler.start()
        print(f"Serie fun commands loaded. Database: {DB_PATH}")

    def cog_unload(self) -> None:
        self.time_capsule_scheduler.cancel()

    @staticmethod
    def _valid_guild(interaction: discord.Interaction) -> bool:
        return (
            interaction.guild is not None
            and interaction.guild.id == GUILD_ID
        )

    async def _resolve_destination(
        self,
        interaction: discord.Interaction,
        selected_channel: Optional[discord.TextChannel],
    ):
        """Use selected text channel, otherwise the exact invocation channel."""
        guild = interaction.guild
        if guild is None:
            return None

        if selected_channel is not None:
            return selected_channel

        current = interaction.channel
        if isinstance(current, (discord.TextChannel, discord.Thread)):
            return current

        # Running in a forum parent (rather than inside a post) is ambiguous.
        return None

    async def _check_destination(
        self,
        interaction: discord.Interaction,
        channel,
    ) -> tuple[bool, str]:
        member = interaction.user
        guild = interaction.guild

        if guild is None or not isinstance(member, discord.Member):
            return False, "This command can only be used by a server member."

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return (
                False,
                "Choose a text channel, or run the command inside the forum post/thread.",
            )

        if isinstance(channel, discord.Thread):
            if channel.archived:
                return (
                    False,
                    "This thread is archived. Reopen it first, then try again.",
                )
            if channel.locked:
                return (
                    False,
                    "This thread is locked. Ask a moderator to unlock it first.",
                )

        if not _member_can_send(channel, member):
            if isinstance(channel, discord.Thread):
                return (
                    False,
                    "❌ You don't have permission to send messages in this thread.",
                )
            return (
                False,
                "❌ You don't have permission to send messages in that channel.",
            )

        if not _bot_can_send(channel, guild):
            return (
                False,
                "Serie doesn't have permission to send messages in that destination.",
            )

        return True, ""

    async def _send_anonymous(
        self,
        interaction: discord.Interaction,
        channel,
        message: str,
    ) -> None:
        allowed, reason = await self._check_destination(interaction, channel)
        if not allowed:
            await interaction.followup.send(reason, ephemeral=True)
            return

        try:
            sent_message = await channel.send(
                content=message,
                allowed_mentions=_allowed_mentions_for(
                    interaction.user, channel, message
                ),
                suppress_embeds=False,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "Discord denied Serie permission to send there.",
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

        try:
            _record_send_audit(
                guild_id=interaction.guild_id,
                user_id=interaction.user.id,
                username=str(interaction.user),
                invocation_channel_id=interaction.channel_id,
                destination_channel_id=channel.id,
                destination_channel_name=getattr(channel, "name", "unknown"),
                message_id=getattr(locals().get("sent_message"), "id", None),
            )
        except sqlite3.Error as error:
            # The public send already succeeded; keep that success intact.
            print(f"Serie /send audit logging failed: {error}")

        await interaction.followup.send(
            f"Your message was sent to {channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(
        name="send",
        description="Send an anonymous message through Serie.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        content=r"Message to send. Use \n for line breaks.",
        channel="Optional text channel. Defaults to this channel or thread.",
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

        destination = await self._resolve_destination(interaction, channel)
        if destination is None:
            await interaction.response.send_message(
                "I couldn't determine a message destination. Run `/send` "
                "inside a text channel or a forum post/thread, or select a text channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._send_anonymous(interaction, destination, message)

    @app_commands.command(
        name="sendlogs",
        description="View recent anonymous /send usage (server administrators only).",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def sendlogs(self, interaction: discord.Interaction) -> None:
        """Show who successfully used /send during the previous 12 hours."""
        if interaction.guild is None or interaction.guild.id != GUILD_ID:
            await interaction.response.send_message(
                "This command is only available in the configured server.",
                ephemeral=True,
            )
            return

        member = interaction.user
        if not isinstance(member, discord.Member) or not member.guild_permissions.administrator:
            await interaction.response.send_message(
                "You need the Administrator permission to view these logs.",
                ephemeral=True,
            )
            return

        try:
            with _connect() as connection:
                _cleanup_expired_send_audit(connection)
                rows = connection.execute(
                    """
                    SELECT username, user_id, destination_channel_name,
                           destination_channel_id, sent_at
                    FROM send_audit
                    WHERE guild_id = ?
                    ORDER BY sent_at DESC
                    LIMIT ?
                    """,
                    (interaction.guild.id, SEND_AUDIT_DISPLAY_LIMIT),
                ).fetchall()
        except sqlite3.Error as error:
            print(f"Serie /sendlogs database error: {error}")
            await interaction.response.send_message(
                "I couldn't read the send audit database right now.",
                ephemeral=True,
            )
            return

        if not rows:
            await interaction.response.send_message(
                "There are no successful `/send` records from the last 12 hours.",
                ephemeral=True,
            )
            return

        lines = []
        for row in rows:
            sent_at = datetime.fromtimestamp(
                float(row["sent_at"]), LOCAL_TIMEZONE
            ).strftime("%d %b %Y, %I:%M:%S %p IST")
            lines.append(
                f"**{discord.utils.escape_markdown(row['username'])}** "
                f"(<@{int(row['user_id'])}>)\n"
                f"Destination: <#{int(row['destination_channel_id'])}> "
                f"({discord.utils.escape_markdown(row['destination_channel_name'])})\n"
                f"Used: {sent_at}"
            )

        output = "**Serie — Recent `/send` audit**\n" + "\n\n".join(lines)
        await interaction.response.send_message(
            output[:1900],
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(
        name="timecapsule",
        description="Schedule a message for Serie to deliver in the future.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        content=r"Message to deliver. Use \n for line breaks.",
        date="Delivery date in YYYY-MM-DD format (India time).",
        time="Delivery time in 24-hour HH:MM format (India time).",
        channel="Optional text channel. Defaults to this channel or thread.",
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

        destination = await self._resolve_destination(interaction, channel)
        if destination is None:
            await interaction.response.send_message(
                "I couldn't determine a message destination. Run `/timecapsule` "
                "inside a text channel or a forum post/thread, or select a text channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        allowed, reason = await self._check_destination(interaction, destination)
        if not allowed:
            await interaction.followup.send(reason, ephemeral=True)
            return

        guild = interaction.guild
        member = interaction.user
        assert guild is not None and isinstance(member, discord.Member)

        # A private-thread command invocation implies access, but verify
        # membership explicitly before persisting the scheduled message.
        if isinstance(destination, discord.Thread) and destination.is_private():
            try:
                is_member = await _private_thread_member_check(
                    destination, member.id
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    "I couldn't verify your private-thread membership. Please try again.",
                    ephemeral=True,
                )
                return

            if not is_member:
                await interaction.followup.send(
                    "You must be a member of that private thread to schedule a message there.",
                    ephemeral=True,
                )
                return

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
                        destination.id,
                        member.id,
                        message,
                        delivery_at.astimezone(timezone.utc).timestamp(),
                        datetime.now(timezone.utc).timestamp(),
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
            f"**Destination:** {destination.mention}",
            ephemeral=True,
        )

    @tasks.loop(seconds=SCHEDULER_INTERVAL_SECONDS)
    async def time_capsule_scheduler(self) -> None:
        try:
            _cleanup_expired_send_audit()
        except sqlite3.Error as error:
            print(f"Serie send-audit cleanup failed: {error}")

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
                continue

            destination = await _fetch_channel_or_thread(
                self.bot, guild, int(capsule["channel_id"])
            )
            if destination is None:
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Time capsule {capsule_id} failed: destination unavailable."
                )
                continue

            if isinstance(destination, discord.Thread):
                if destination.archived or destination.locked:
                    _set_capsule_status(capsule_id, "failed")
                    print(
                        f"Time capsule {capsule_id} failed: thread is archived or locked."
                    )
                    continue

            creator_id = capsule["creator_id"]
            if creator_id is None:
                # Older records lack creator identity. Fail closed rather than
                # sending with the bot's elevated permissions.
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Time capsule {capsule_id} failed: creator ID missing; "
                    "cannot verify member permissions."
                )
                continue

            try:
                creator = guild.get_member(int(creator_id))
                if creator is None:
                    creator = await guild.fetch_member(int(creator_id))
            except discord.NotFound:
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Time capsule {capsule_id} failed: creator left the server."
                )
                continue
            except discord.Forbidden:
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Time capsule {capsule_id} failed: creator membership "
                    "could not be verified."
                )
                continue
            except discord.HTTPException as error:
                print(
                    f"Time capsule {capsule_id} will retry; creator lookup failed: {error}"
                )
                continue

            # Re-check the creator's current channel/thread permission.
            if not _member_can_send(destination, creator):
                _set_capsule_status(capsule_id, "failed")
                print(
                    f"Time capsule {capsule_id} failed: creator no longer has "
                    "permission to send in the destination."
                )
                continue

            if isinstance(destination, discord.Thread) and destination.is_private():
                try:
                    still_member = await _private_thread_member_check(
                        destination, creator.id
                    )
                except discord.HTTPException as error:
                    print(
                        f"Time capsule {capsule_id} will retry; private-thread "
                        f"membership check failed: {error}"
                    )
                    continue
                if not still_member:
                    _set_capsule_status(capsule_id, "failed")
                    print(
                        f"Time capsule {capsule_id} failed: creator is no longer "
                        "a member of the private thread."
                    )
                    continue

            if not _bot_can_send(destination, guild):
                print(
                    f"Time capsule {capsule_id} will retry: Serie currently "
                    "lacks send permission."
                )
                continue

            try:
                await destination.send(
                    content=str(capsule["message"]),
                    allowed_mentions=_allowed_mentions_for(
                        creator, destination, str(capsule["message"])
                    ),
                    suppress_embeds=False,
                )
            except discord.Forbidden:
                print(
                    f"Time capsule {capsule_id} will retry: Discord denied "
                    "Serie's send request."
                )
            except discord.NotFound:
                _set_capsule_status(capsule_id, "failed")
            except discord.HTTPException as error:
                print(f"Time capsule {capsule_id} will retry: {error}")
            else:
                _set_capsule_status(capsule_id, "sent")
                print(f"Serie delivered time capsule {capsule_id}.")

    @time_capsule_scheduler.before_loop
    async def before_time_capsule_scheduler(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Fun(bot))

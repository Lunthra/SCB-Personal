"""Standalone Discord streak forum helper cog.

Load with ``await bot.load_extension("streak")``. Configuration is kept in
this module so the existing bot.py does not need streak-specific logic.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

log = logging.getLogger(__name__)

# Server-specific settings
FORUM_CHANNEL_ID = 1579110295274655815
STREAK_UPDATE_ROLE_ID = 1579106562050629632
MODERATOR_ROLE_IDS = frozenset({
    1470729054477881387,
    1511871269786751056,
    1498339968500629585,
})
ADMIN_ROLE_IDS = frozenset({
    1470729054477881387,
    1511871269786751056,
})
EXEMPT_ROLE_IDS = MODERATOR_ROLE_IDS | ADMIN_ROLE_IDS

TIMEZONE = ZoneInfo("Asia/Kolkata")
PIN_DURATION = timedelta(days=7)
DATABASE_PATH = Path(__file__).resolve().with_name("streak.sqlite3")
MARKER_TEXT = "streak update"
# Discord forum tags have their own snowflake IDs. Configure this from the
# forum's tag editor if you want an exact ID match; by default matching uses
# the forum tag name, independent of capitalization.
STREAK_FORUM_TAG_ID: Optional[int] = None


class StreakCog(commands.Cog):
    """Enforce the daily mention limit and manage seven-day pins."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._db_lock = asyncio.Lock()
        self._pin_tasks: dict[int, asyncio.Task[None]] = {}
        self._startup_reconcile_task: Optional[asyncio.Task[None]] = None
        self._ensure_database()

    def cog_unload(self) -> None:
        self.unpin_due_messages.cancel()
        if self._startup_reconcile_task is not None:
            self._startup_reconcile_task.cancel()
        for task in self._pin_tasks.values():
            task.cancel()

    @staticmethod
    def _connect() -> sqlite3.Connection:
        connection = sqlite3.connect(DATABASE_PATH, timeout=30)
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _ensure_database(self) -> None:
        DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS daily_mentions (
                    forum_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    local_date TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    PRIMARY KEY (forum_id, user_id, local_date)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_unpins (
                    message_id INTEGER PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    unpin_at REAL NOT NULL
                )
            """)

    async def _claim_daily_mention(self, message: discord.Message) -> bool:
        """Atomically consume this user's allowance for today's IST date."""
        local_date = datetime.now(TIMEZONE).date().isoformat()
        async with self._db_lock:
            try:
                with self._connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    cursor = connection.execute(
                        """INSERT OR IGNORE INTO daily_mentions
                           (forum_id, user_id, local_date, message_id)
                           VALUES (?, ?, ?, ?)""",
                        (FORUM_CHANNEL_ID, message.author.id, local_date, message.id),
                    )
                    return cursor.rowcount == 1
            except sqlite3.Error:
                log.exception("Could not record streak mention allowance")
                # Fail closed: do not allow an untracked role ping.
                return False

    async def _has_daily_claim(self, message_id: int) -> bool:
        async with self._db_lock:
            with self._connect() as connection:
                return connection.execute(
                    "SELECT 1 FROM daily_mentions WHERE message_id = ? LIMIT 1",
                    (message_id,),
                ).fetchone() is not None

    async def _warn_and_remove_role_ping(self, message: discord.Message) -> None:
        """Keep an over-limit post, but remove its ping and notify its author."""
        try:
            # Edit the role mention out before sending a warning so the
            # disallowed ping cannot remain live in the channel.
            content = message.content.replace(
                f"<@&{STREAK_UPDATE_ROLE_ID}>", "Streak Update"
            ).replace(f"<@!&{STREAK_UPDATE_ROLE_ID}>", "Streak Update")
            await message.edit(
                content=content,
                allowed_mentions=discord.AllowedMentions.none(),
                reason="Daily Streak Update role mention limit exceeded",
            )
        except discord.NotFound:
            return
        except discord.Forbidden:
            log.warning("Missing permission to remove over-limit role ping %s", message.id)
            # Still try to tell the member why the role ping could not be
            # handled; the warning itself cannot ping the role.
        except discord.HTTPException:
            log.exception("Could not remove over-limit role ping %s", message.id)

        try:
            await message.reply(
                f"{message.author.mention}, you've already used your Streak Update role mention for today. "
                "Your message is still here, but the role won't be pinged again until the next day.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not send daily-limit warning for message %s", message.id)

    @staticmethod
    def _is_streak_thread(channel: discord.abc.GuildChannel) -> bool:
        return isinstance(channel, discord.Thread) and channel.parent_id == FORUM_CHANNEL_ID

    @staticmethod
    def _is_exempt(member: discord.Member) -> bool:
        return bool({role.id for role in member.roles} & EXEMPT_ROLE_IDS)

    @staticmethod
    def _contains_role_mention(message: discord.Message) -> bool:
        return any(role.id == STREAK_UPDATE_ROLE_ID for role in message.role_mentions)

    @staticmethod
    def _contains_marker_only(message: discord.Message) -> bool:
        """Recognize a follow-up whose meaningful content is just the marker.

        This accepts a real role mention by itself and a plain-text
        ``Streak Update`` marker. Attachments/embeds disqualify it.
        """
        if message.attachments or message.embeds:
            return False
        content = message.content.strip()
        if not content:
            return False
        mention_token = f"<@&{STREAK_UPDATE_ROLE_ID}>"
        normalized = content.replace(mention_token, "").strip(" \t\r\n.,:;!-*_`~")
        return not normalized or normalized.casefold() == MARKER_TEXT

    @classmethod
    def _is_streak_ping_message(cls, message: discord.Message) -> bool:
        """Accept a role ping with optional short text (e.g. ``test @role:``)."""
        if cls._contains_role_mention(message):
            return True
        content = message.content.strip()
        if not content:
            return False
        # Discord can omit role_mentions when the bot lacks message content
        # intent. Still recognize the visible configured role mention token.
        role_token = f"<@&{STREAK_UPDATE_ROLE_ID}>"
        if role_token not in content and f"@Streak Update".casefold() not in content.casefold():
            return False
        return True

    async def _pin_for_seven_days(self, message: discord.Message) -> None:
        """Pin once, persist the deadline, and ensure one local timer exists."""
        now = datetime.now(timezone.utc).timestamp()
        deadline = now + PIN_DURATION.total_seconds()
        async with self._db_lock:
            try:
                with self._connect() as connection:
                    row = connection.execute(
                        "SELECT unpin_at FROM scheduled_unpins WHERE message_id = ?",
                        (message.id,),
                    ).fetchone()
                    if row is not None:
                        # Existing schedule is authoritative; never extend the
                        # seven-day window when the same update is observed twice.
                        deadline = float(row[0])
                    else:
                        log.info(
                            "Streak pin requested: forum=%s thread=%s message=%s already_pinned=%s",
                            FORUM_CHANNEL_ID,
                            getattr(message.channel, "id", None),
                            message.id,
                            message.pinned,
                        )
                        if not message.pinned:
                            await message.pin(reason="Streak update: pin for seven days")
                        connection.execute(
                            "INSERT INTO scheduled_unpins (message_id, channel_id, unpin_at) VALUES (?, ?, ?)",
                            (message.id, message.channel.id, deadline),
                        )
            except discord.NotFound:
                return
            except discord.Forbidden:
                log.exception(
                    "Discord denied pin for streak message %s in channel/thread %s; "
                    "grant the bot Manage Messages and Read Message History",
                    message.id,
                    getattr(message.channel, "id", None),
                )
                return
            except discord.HTTPException:
                log.exception("Discord failed to pin streak message %s", message.id)
                return
            except sqlite3.Error:
                log.exception("Could not persist unpin deadline for %s", message.id)
                return

        self._schedule_unpin(message.id, message.channel.id, deadline)

    def _schedule_unpin(self, message_id: int, channel_id: int, deadline: float) -> None:
        current = self._pin_tasks.get(message_id)
        if current is not None and not current.done():
            return
        self._pin_tasks[message_id] = asyncio.create_task(
            self._wait_and_unpin(message_id, channel_id, deadline),
            name=f"streak-unpin-{message_id}",
        )

    async def _wait_and_unpin(self, message_id: int, channel_id: int, deadline: float) -> None:
        try:
            await asyncio.sleep(max(0.0, deadline - datetime.now(timezone.utc).timestamp()))
            await self._unpin(message_id, channel_id)
        finally:
            self._pin_tasks.pop(message_id, None)

    async def _unpin(self, message_id: int, channel_id: int) -> None:
        completed = False
        try:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(channel_id)
            if not hasattr(channel, "fetch_message"):
                raise discord.NotFound(response=None, message="Channel unavailable")
            message = await channel.fetch_message(message_id)
            if message.pinned:
                await message.unpin(reason="Streak update pin expired after seven days")
            completed = True
        except discord.NotFound:
            # Deleted message or thread: the persisted job can be discarded.
            completed = True
        except discord.Forbidden:
            log.warning("Missing permission to unpin streak message %s", message_id)
            # Keep the row so a later restart can retry.
            return
        except discord.HTTPException:
            log.exception("Discord failed to unpin streak message %s", message_id)
            return
        if completed:
            async with self._db_lock:
                with self._connect() as connection:
                    connection.execute("DELETE FROM scheduled_unpins WHERE message_id = ?", (message_id,))

    @tasks.loop(minutes=1)
    async def unpin_due_messages(self) -> None:
        async with self._db_lock:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT message_id, channel_id, unpin_at FROM scheduled_unpins WHERE unpin_at <= ?",
                    (datetime.now(timezone.utc).timestamp(),),
                ).fetchall()
        for message_id, channel_id, deadline in rows:
            self._schedule_unpin(int(message_id), int(channel_id), float(deadline))

    @unpin_due_messages.before_loop
    async def before_unpin_due_messages(self) -> None:
        await self.bot.wait_until_ready()

    async def _previous_relevant_message(self, message: discord.Message) -> Optional[discord.Message]:
        """Find the closest earlier non-marker post in this same thread."""
        if not isinstance(message.channel, discord.Thread):
            return None
        try:
            async for earlier in message.channel.history(
                limit=50, before=message, oldest_first=False
            ):
                if earlier.author.bot:
                    continue
                if self._contains_marker_only(earlier):
                    continue
                if earlier.content.strip() or earlier.attachments or earlier.embeds:
                    return earlier
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not find preceding streak message in thread %s", message.channel.id)
        return None

    async def _process_streak_message(self, message: discord.Message, *, edited: bool = False) -> None:
        if not self._is_streak_thread(message.channel):
            return
        if not isinstance(message.author, discord.Member) or message.author.bot:
            return

        role_mentioned = self._is_streak_ping_message(message)
        if role_mentioned and not self._is_exempt(message.author):
            # New posts claim the daily allowance; an edit to add a mention
            # claims it too. Existing mentions are only reprocessed after a
            # newly added role ping (handled by on_message_edit below).
            already_claimed = edited and await self._has_daily_claim(message.id)
            if not already_claimed and not await self._claim_daily_mention(message):
                await self._warn_and_remove_role_ping(message)
                return
        elif role_mentioned and edited and not self._is_exempt(message.author):
            if not await self._has_daily_claim(message.id):
                if not await self._claim_daily_mention(message):
                    await self._warn_and_remove_role_ping(message)
                    return

        if role_mentioned:
            # When the ping is in a follow-up, pin the member's immediately
            # preceding progress post. If they tagged their own progress
            # message directly, use that message itself.
            target = await self._previous_relevant_message(message)
            if target is None:
                target = message
        elif self._contains_marker_only(message):
            target = await self._previous_relevant_message(message)
        else:
            return

        if target is not None:
            log.info(
                "Streak trigger detected in thread=%s trigger_message=%s; pin target=%s",
                message.channel.id,
                message.id,
                target.id,
            )
            await self._pin_for_seven_days(target)

    @commands.Cog.listener("on_message")
    async def on_message(self, message: discord.Message) -> None:
        # Forum starter messages are also sent through on_message. This covers
        # a starter created with the Streak Update forum tag even when Discord's
        # thread-create payload arrives before the tag metadata is populated.
        if (
            isinstance(message.channel, discord.Thread)
            and message.channel.parent_id == FORUM_CHANNEL_ID
            and message.id == message.channel.id
            and await self._has_streak_forum_tag(message.channel)
        ):
            log.info(
                "Streak forum tag detected on starter thread=%s message=%s",
                message.channel.id,
                message.id,
            )
            await self._pin_for_seven_days(message)
            return
        await self._process_streak_message(message)

    @commands.Cog.listener("on_message_edit")
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        # Only a newly added role mention consumes allowance and triggers work.
        before_has_role = self._is_streak_ping_message(before)
        after_has_role = self._is_streak_ping_message(after)
        if after_has_role and not before_has_role:
            await self._process_streak_message(after, edited=True)
        elif not after_has_role and self._contains_marker_only(after):
            # A marker-only follow-up can also be corrected by edit.
            await self._process_streak_message(after, edited=True)

    @commands.Cog.listener("on_thread_update")
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if after.parent_id != FORUM_CHANNEL_ID:
            return
        old_ids = {tag.id for tag in getattr(before, "applied_tags", ())}
        new_ids = {tag.id for tag in getattr(after, "applied_tags", ())}
        if old_ids == new_ids or not await self._has_streak_forum_tag(after):
            return
        log.info("Streak forum tag added to thread=%s; pinning starter", after.id)
        try:
            starter = await after.fetch_message(after.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not fetch starter message for forum thread %s", after.id)
            return
        await self._pin_for_seven_days(starter)

    async def _has_streak_forum_tag(self, thread: discord.Thread) -> bool:
        """Match applied tag IDs against the parent forum's tag definitions."""
        tags = getattr(thread, "applied_tags", ())
        if STREAK_FORUM_TAG_ID is not None:
            return any(tag.id == STREAK_FORUM_TAG_ID for tag in tags)
        parent = thread.parent
        if parent is None:
            try:
                parent = await self.bot.fetch_channel(FORUM_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not resolve forum tags for thread %s", thread.id)
                return False
        applied_ids = {tag.id for tag in tags}
        return any(
            tag.id in applied_ids and tag.name.strip().casefold() == MARKER_TEXT
            for tag in getattr(parent, "available_tags", ())
        )

    @commands.Cog.listener("on_thread_create")
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """Pin a forum starter immediately when created with the streak tag."""
        if thread.parent_id != FORUM_CHANNEL_ID or not await self._has_streak_forum_tag(thread):
            return
        try:
            starter = await thread.fetch_message(thread.id)
        except discord.NotFound:
            # The starter may not be visible immediately after thread create.
            await asyncio.sleep(1)
            try:
                starter = await thread.fetch_message(thread.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch tagged forum starter %s", thread.id)
                return
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not fetch tagged forum starter %s", thread.id)
            return
        await self._pin_for_seven_days(starter)

    async def _startup_reconcile(self) -> None:
        """Wait for login, then restore timers and inspect tagged forum posts."""
        await self.bot.wait_until_ready()

        # Restore persisted unpin jobs only after the client is connected.
        async with self._db_lock:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT message_id, channel_id, unpin_at FROM scheduled_unpins"
                ).fetchall()
        for message_id, channel_id, deadline in rows:
            self._schedule_unpin(int(message_id), int(channel_id), float(deadline))

        forum = self.bot.get_channel(FORUM_CHANNEL_ID)
        if forum is None:
            try:
                forum = await self.bot.fetch_channel(FORUM_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not access configured streak forum %s", FORUM_CHANNEL_ID)
                return
        if not isinstance(forum, discord.ForumChannel):
            log.error("Configured streak channel %s is not a forum channel", FORUM_CHANNEL_ID)
            return
        try:
            for thread in forum.threads:
                if await self._has_streak_forum_tag(thread):
                    starter = await thread.fetch_message(thread.id)
                    await self._pin_for_seven_days(starter)
            # Fetch active threads too; forum.threads cache may be incomplete.
            async for thread in forum.archived_threads(limit=100, private=False):
                if await self._has_streak_forum_tag(thread):
                    starter = await thread.fetch_message(thread.id)
                    await self._pin_for_seven_days(starter)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not reconcile tagged streak forum posts")

    async def cog_load(self) -> None:
        self.unpin_due_messages.start()
        # Extension loading can happen inside setup_hook, before login. Do not
        # await wait_until_ready here: that would block setup_hook itself.
        self._startup_reconcile_task = asyncio.create_task(
            self._startup_reconcile(), name="streak-startup-reconcile"
        )


async def setup(bot: commands.Bot) -> None:
    """discord.py extension entry point."""
    await bot.add_cog(StreakCog(bot))

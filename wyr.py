"""Would You Rather question scheduling and native poll commands.

Load this cog with ``await bot.load_extension("wyr")``. Only future scheduled
questions are stored in ``wyr.db``; image bytes are never persisted.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands


DATA_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(DATA_DIR, "wyr.db")
EMBED_COLOR = discord.Color(0x9B59B6)
LOCAL_TIMEZONE = ZoneInfo("Asia/Kolkata")
DESTINATION_CHANNEL_ID = 1534379398877155541
ANNOUNCEMENT_ROLE_ID = 1501217452489572533
MAX_DURATION_HOURS = 24 * 7


def _two_years_from_now():
    now = datetime.now(LOCAL_TIMEZONE)
    try:
        return now.replace(year=now.year + 2)
    except ValueError:  # Feb 29 two years before a non-leap year.
        return now.replace(year=now.year + 2, month=2, day=28)


def _connect():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _init_db():
    with _connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS pending_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            due_at REAL NOT NULL,
            title TEXT NOT NULL,
            question TEXT NOT NULL DEFAULT '',
            image_url TEXT,
            duration_hours INTEGER NOT NULL,
            created_by INTEGER NOT NULL
        )""")
        # Upgrade and slim scheduled entries created by the earlier WYR draft.
        columns = {row[1] for row in db.execute("PRAGMA table_info(pending_questions)")}
        if "option_a" in columns:
            question_expression = (
                "COALESCE(NULLIF(question, ''), "
                "'Would you rather ' || option_a || ' or ' || option_b || '?')"
                if "question" in columns
                else "'Would you rather ' || option_a || ' or ' || option_b || '?'"
            )
            db.execute("""CREATE TABLE pending_questions_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                due_at REAL NOT NULL,
                title TEXT NOT NULL,
                question TEXT NOT NULL,
                image_url TEXT,
                duration_hours INTEGER NOT NULL,
                created_by INTEGER NOT NULL
            )""")
            db.execute(f"""INSERT INTO pending_questions_new
                (id, guild_id, channel_id, due_at, title, question, image_url, duration_hours, created_by)
                SELECT id, guild_id, channel_id, due_at, title, {question_expression}, image_url, duration_hours, created_by
                FROM pending_questions""")
            db.execute("DROP TABLE pending_questions")
            db.execute("ALTER TABLE pending_questions_new RENAME TO pending_questions")
        elif "question" not in columns:
            db.execute("ALTER TABLE pending_questions ADD COLUMN question TEXT NOT NULL DEFAULT ''")
        # Channel and role IDs are fixed in code, so there is no permanent
        # destination config to store in SQLite.
        db.execute("DROP TABLE IF EXISTS wyr_config")


def _insert_question(guild_id, channel_id, due_at, title, question, image_url, duration_hours, created_by):
    with _connect() as db:
        cur = db.execute("""INSERT INTO pending_questions
            (guild_id, channel_id, due_at, title, question, image_url, duration_hours, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (guild_id, channel_id, due_at, title, question, image_url, duration_hours, created_by))
        return cur.lastrowid


def _fetch_question(question_id):
    with _connect() as db:
        row = db.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
    return dict(row) if row else None


def _all_questions(guild_id):
    with _connect() as db:
        rows = db.execute("SELECT * FROM pending_questions WHERE guild_id = ? ORDER BY due_at", (guild_id,)).fetchall()
    return [dict(row) for row in rows]


def _delete_question(question_id):
    with _connect() as db:
        db.execute("DELETE FROM pending_questions WHERE id = ?", (question_id,))


def _update_question(question_id, values):
    with _connect() as db:
        db.execute("""UPDATE pending_questions SET title=?, question=?, image_url=?
            WHERE id=?""", (*values, question_id))


def _clean_thread_name(title: str) -> str:
    title = re.sub(r"[^\w\- ]", "", title, flags=re.UNICODE).strip()
    title = re.sub(r"\s+", " ", title)
    return (f"WYR â€” {title}" if title else "Would You Rather discussion")[:100]


def _build_embed(row):
    embed = discord.Embed(
        title=row["title"],
        description=row["question"],
        color=EMBED_COLOR,
    )
    if row["image_url"]:
        embed.set_image(url=row["image_url"])
    return embed


async def _publish(bot: commands.Bot, row):
    channel = bot.get_channel(row["channel_id"])
    if channel is None:
        channel = await bot.fetch_channel(row["channel_id"])
    if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.ForumChannel)):
        raise TypeError("The selected destination is not a text channel.")
    role_mention = f" <@&{ANNOUNCEMENT_ROLE_ID}>"
    allowed_roles = [discord.Object(id=ANNOUNCEMENT_ROLE_ID)]
    message = await channel.send(
        content=f"@everyone{role_mention}",
        embed=_build_embed(row),
        allowed_mentions=discord.AllowedMentions(
            everyone=True,
            roles=allowed_roles,
            users=False,
            replied_user=False,
        ),
    )
    try:
        await message.create_thread(
            name=_clean_thread_name(row["title"]),
            # Discord's longest supported inactivity window is 7 days.
            # The thread is never automatically locked or deleted.
            auto_archive_duration=10080,
            reason="WYR discussion thread",
        )
    except (discord.Forbidden, discord.HTTPException):
        # Publication succeeded; do not leave its pending database record behind.
        pass
    return message


class WyrEditModal(discord.ui.Modal, title="Edit scheduled WYR"):
    title_text = discord.ui.TextInput(label="Question title", max_length=256)
    question = discord.ui.TextInput(label="Full Would You Rather question", style=discord.TextStyle.paragraph, max_length=2000)
    image_url = discord.ui.TextInput(label="Image URL (optional)", required=False, max_length=500)

    def __init__(self, cog, row):
        super().__init__()
        self.cog = cog
        self.question_id = row["id"]
        self.title_text.default = row["title"]
        self.question.default = row["question"]
        self.image_url.default = row["image_url"] or ""

    async def on_submit(self, interaction: discord.Interaction):
        _update_question(self.question_id, (
            self.title_text.value.strip(), self.question.value.strip(),
            self.image_url.value.strip() or None,
        ))
        await interaction.response.send_message(f"Updated scheduled WYR #{self.question_id}.", ephemeral=True)


class WyrCog(commands.Cog):
    wyr = app_commands.Group(name="wyr", description="Create and manage Would You Rather questions")

    def __init__(self, bot):
        self.bot = bot
        _init_db()
        self.scheduler_task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self.scheduler_task = asyncio.create_task(self._scheduler(), name="wyr-scheduler")

    async def cog_unload(self):
        if self.scheduler_task:
            self.scheduler_task.cancel()

    async def _scheduler(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            due = [row for row in _all_questions_for_all_guilds() if row["due_at"] <= time.time()]
            for row in due:
                try:
                    await _publish(self.bot, row)
                except (discord.HTTPException, OSError, TypeError) as error:
                    print(f"WYR scheduled question #{row['id']} is still pending: {error}")
                    continue
                _delete_question(row["id"])
            await asyncio.sleep(15)

    async def _admin_check(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("Use WYR commands in a server.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message("You need Manage Messages permission.", ephemeral=True)
            return False
        return True

    @wyr.command(name="create", description="Publish a WYR question now or schedule it")
    @app_commands.describe(title="Short title shown above the question", question="The complete Would You Rather question, including both choices",
        image="Optional image upload", publish_at="Optional India time (IST): YYYY-MM-DD HH:MM")
    async def create(self, interaction: discord.Interaction, title: str, question: str,
        image: Optional[discord.Attachment] = None,
        publish_at: Optional[str] = None):
        if not await self._admin_check(interaction):
            return
        channel = interaction.guild.get_channel(DESTINATION_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(DESTINATION_CHANNEL_ID)
            except discord.HTTPException:
                channel = None
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
            await interaction.response.send_message(
                "The fixed WYR destination channel is unavailable in this server. Check its configured ID.",
                ephemeral=True,
            )
            return
        if image is not None and image.content_type and not image.content_type.startswith("image/"):
            await interaction.response.send_message("The attachment must be an image.", ephemeral=True)
            return
        # Download-free URL only; Discord attachment CDN hosts the uploaded image.
        row = {"title": title.strip(), "question": question.strip(),
               "image_url": image.url if image else None}
        due_at = time.time()
        if publish_at:
            try:
                scheduled = datetime.strptime(publish_at, "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TIMEZONE)
            except ValueError:
                await interaction.response.send_message("Use India time in `YYYY-MM-DD HH:MM` format (IST).", ephemeral=True)
                return
            due_at = scheduled.timestamp()
            if due_at <= time.time() or scheduled > _two_years_from_now():
                await interaction.response.send_message("Choose a future time within two years.", ephemeral=True)
                return
        if due_at <= time.time():
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
                await _publish(self.bot, {**row, "channel_id": channel.id, "guild_id": interaction.guild_id})
            except (discord.HTTPException, TypeError) as error:
                await interaction.followup.send(f"Could not publish the WYR: {error}", ephemeral=True)
                return
            await interaction.followup.send(f"Published the WYR in {channel.mention}.", ephemeral=True)
            return
        question_id = _insert_question(interaction.guild_id, channel.id, due_at, row["title"], row["question"],
            row["image_url"], MAX_DURATION_HOURS, interaction.user.id)
        await interaction.response.send_message(
            f"Scheduled WYR #{question_id} for {scheduled:%Y-%m-%d %H:%M} IST in {channel.mention}.",
            ephemeral=True,
        )

    @wyr.command(name="poll", description="Create an independent native Discord poll")
    @app_commands.describe(question="Poll question", option_a="Choice A", option_b="Choice B", duration_hours="Poll duration")
    async def poll(self, interaction: discord.Interaction, question: str, option_a: str, option_b: str,
                   duration_hours: app_commands.Range[int, 1, MAX_DURATION_HOURS] = 48):
        if not await self._admin_check(interaction):
            return
        channel = interaction.guild.get_channel(DESTINATION_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(DESTINATION_CHANNEL_ID)
            except discord.HTTPException:
                channel = None
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
            await interaction.response.send_message(
                "The fixed WYR destination channel is unavailable in this server. Check its configured ID.",
                ephemeral=True,
            )
            return
        try:
            poll = discord.Poll(question=question, duration=timedelta(hours=duration_hours))
            poll.add_answer(text=option_a)
            poll.add_answer(text=option_b)
            await interaction.response.defer(ephemeral=True, thinking=True)
            await channel.send(poll=poll)
        except (AttributeError, TypeError, discord.HTTPException) as error:
            await interaction.followup.send(f"Could not create the native Discord poll: {error}", ephemeral=True)
            return
        await interaction.followup.send(f"Poll posted in {channel.mention}.", ephemeral=True)

    @wyr.command(name="list", description="List scheduled WYR questions")
    async def list_scheduled(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        rows = _all_questions(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("No WYR questions are scheduled.", ephemeral=True)
            return
        lines = [f"`#{r['id']}` Â· <t:{int(r['due_at'])}:f> Â· <#{r['channel_id']}> Â· {r['title']}" for r in rows]
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @wyr.command(name="edit", description="Edit a scheduled WYR question")
    async def edit_scheduled(self, interaction: discord.Interaction, question_id: int):
        if not await self._admin_check(interaction):
            return
        row = _fetch_question(question_id)
        if not row or row["guild_id"] != interaction.guild_id:
            await interaction.response.send_message("That scheduled question was not found.", ephemeral=True)
            return
        await interaction.response.send_modal(WyrEditModal(self, row))

    @wyr.command(name="cancel", description="Cancel a scheduled WYR question")
    async def cancel_scheduled(self, interaction: discord.Interaction, question_id: int):
        if not await self._admin_check(interaction):
            return
        row = _fetch_question(question_id)
        if not row or row["guild_id"] != interaction.guild_id:
            await interaction.response.send_message("That scheduled question was not found.", ephemeral=True)
            return
        _delete_question(question_id)
        await interaction.response.send_message(f"Cancelled scheduled WYR #{question_id}.", ephemeral=True)

    @wyr.command(name="end", description="End and archive a WYR discussion thread")
    @app_commands.describe(thread="The active WYR discussion thread")
    async def end_discussion(self, interaction: discord.Interaction, thread: discord.Thread):
        if not await self._admin_check(interaction):
            return
        if thread.guild.id != interaction.guild_id:
            await interaction.response.send_message("That thread belongs to another server.", ephemeral=True)
            return
        await thread.edit(archived=True, locked=True, reason=f"WYR discussion ended by {interaction.user}")
        await interaction.response.send_message(f"Ended and archived {thread.mention}.", ephemeral=True)

def _all_questions_for_all_guilds():
    with _connect() as db:
        rows = db.execute("SELECT * FROM pending_questions ORDER BY due_at").fetchall()
    return [dict(row) for row in rows]


async def setup(bot: commands.Bot):
    # The main bot copies global commands to its configured guild and syncs it.
    await bot.add_cog(WyrCog(bot))


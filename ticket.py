from __future__ import annotations
import asyncio, re, sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands

TICKET_CATEGORY_ID = 1487396459144937492
LOG_CATEGORY_ID = 1487398630582390929
MODERATOR_ROLE_ID = 1498339968500629585
ADMIN_ROLE_IDS = {1470729054477881387, 1511871269786751056}
DB_PATH = Path(__file__).resolve().with_name("ticket.db")
PANEL_IMAGE_PATH = Path(__file__).resolve().with_name("ticket_banner.png")
ABUSE_TIMEOUT_DAYS = (1, 3, 7, 14, 28)

def connect_db():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db

def init_db():
    with connect_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS counters(guild_id INTEGER NOT NULL,ticket_type TEXT NOT NULL,last_number INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(guild_id,ticket_type));
        CREATE TABLE IF NOT EXISTS tickets(channel_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,ticket_type TEXT NOT NULL,number INTEGER NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,closed_at TEXT,closed_by INTEGER,UNIQUE(guild_id,ticket_type,number));
        CREATE INDEX IF NOT EXISTS tickets_open_lookup ON tickets(guild_id,user_id,ticket_type,status);
        CREATE TABLE IF NOT EXISTS abuse_events(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,event_type TEXT NOT NULL,details TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS punishments(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,reason TEXT NOT NULL,days INTEGER NOT NULL,issued_by INTEGER NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS spam_attempts(guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,last_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(guild_id,user_id));
        CREATE TABLE IF NOT EXISTS settings(guild_id INTEGER PRIMARY KEY,panel_channel_id INTEGER,log_channel_id INTEGER);
        """)

def clean_name(value: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value.casefold())).strip("-")[:30].strip("-") or "member"

def is_staff(member: discord.Member) -> bool:
    return member.guild_permissions.administrator or any(r.id == MODERATOR_ROLE_ID or r.id in ADMIN_ROLE_IDS for r in member.roles)

def make_panel_embed():
    e = discord.Embed(
        title="🏴‍☠️ SCB TICKETS",
        description=(
            "**Need help or have something to share?**\n"
            "Open a private ticket and the moderators will follow up.\n\n"
            "💡 **Suggestion** — Share an idea to improve the community.\n"
            "🚩 **Report** — Privately report a member or incident.\n\n"
            "**Choose an option below to get started.**"
        ),
        color=discord.Color.from_rgb(116, 79, 220),
    )
    e.set_image(url="attachment://ticket_banner.png")
    e.set_footer(text="Your tickets are private to you and the moderators.")
    return e

class TicketTypeSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Choose a ticket type...",min_values=1,max_values=1,options=[discord.SelectOption(label="Suggestion",value="suggestion",emoji="💡",description="Share an idea for the community"),discord.SelectOption(label="Report",value="report",emoji="🚩",description="Privately report a member or incident")],custom_id="tickets:type-select:v1",row=0)
    async def callback(self, interaction):
        cog=interaction.client.get_cog("TicketCog")
        if cog: await cog.create_ticket(interaction,self.values[0])
        else: await interaction.response.send_message("Ticket service is unavailable.",ephemeral=True)

class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketTypeSelect())
    @discord.ui.button(label="My Tickets",style=discord.ButtonStyle.secondary,emoji="🎫",custom_id="tickets:my-tickets:v1",row=1)
    async def my_tickets(self, interaction, button):
        with connect_db() as db:
            rows=db.execute("SELECT ticket_type,number,channel_id FROM tickets WHERE guild_id=? AND user_id=? AND status='open' ORDER BY ticket_type",(interaction.guild_id,interaction.user.id)).fetchall()
        msg="You don't have any open tickets." if not rows else "**Your open tickets:**\n"+"\n".join(f"• **{r['ticket_type'].title()} #{r['number']:03d}** — <#{r['channel_id']}>" for r in rows)
        await interaction.response.send_message(msg,ephemeral=True)

class TicketActionsView(discord.ui.View):
    def __init__(self): super().__init__(timeout=None)
    @discord.ui.button(label="Close Ticket",style=discord.ButtonStyle.danger,emoji="🔒",custom_id="tickets:close:v1")
    async def close(self,interaction,button): await interaction.client.get_cog("TicketCog").close_ticket(interaction)
    @discord.ui.button(label="Report Abuse",style=discord.ButtonStyle.secondary,emoji="⚠️",custom_id="tickets:abuse:v1")
    async def abuse(self,interaction,button):
        if not isinstance(interaction.user,discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators and admins can report ticket abuse.",ephemeral=True); return
        await interaction.client.get_cog("TicketCog").confirm_abuse(interaction)

class TicketCog(commands.Cog):
    def __init__(self,bot):
        self.bot=bot; self._locks={}; init_db(); bot.add_view(TicketPanelView()); bot.add_view(TicketActionsView())
    def lock(self,key): return self._locks.setdefault(key,asyncio.Lock())
    async def log(self,guild,text):
        with connect_db() as db: row=db.execute("SELECT log_channel_id FROM settings WHERE guild_id=?",(guild.id,)).fetchone()
        ch=guild.get_channel(row[0]) if row and row[0] else None
        if ch:
            try: await ch.send(text,allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException: pass
    async def blocked(self,guild,member,kind):
        with connect_db() as db:
            db.execute("INSERT INTO abuse_events(guild_id,user_id,event_type,details) VALUES(?,?,?,?)",(guild.id,member.id,"duplicate_blocked",f"Duplicate {kind} ticket attempt"))
            db.execute("INSERT INTO spam_attempts(guild_id,user_id,attempts,last_at) VALUES(?,?,1,CURRENT_TIMESTAMP) ON CONFLICT(guild_id,user_id) DO UPDATE SET attempts=attempts+1,last_at=CURRENT_TIMESTAMP",(guild.id,member.id))
            n=db.execute("SELECT attempts FROM spam_attempts WHERE guild_id=? AND user_id=?",(guild.id,member.id)).fetchone()[0]
        await self.log(guild,f"Duplicate ticket attempt recorded for {member.mention}: **{kind}** (repeat count: {n}).")
        if n>=4 and n in (4,6,8,10,12): await self.apply_timeout(guild,member,None,"Repeated ticket creation spam")
    async def apply_timeout(self,guild,member,issuer,reason):
        with connect_db() as db:
            count=db.execute("SELECT COUNT(*) FROM punishments WHERE guild_id=? AND user_id=?",(guild.id,member.id)).fetchone()[0]
            days=ABUSE_TIMEOUT_DAYS[min(count,len(ABUSE_TIMEOUT_DAYS)-1)]
        try:
            await member.timeout(timedelta(days=days),reason=reason)
        except (discord.Forbidden,discord.HTTPException) as error:
            await self.log(guild,f"⚠️ Could not timeout {member.mention}; intended duration **{days} days**. Check the bot's Moderate Members permission and role hierarchy. Error: {error}")
            return None
        with connect_db() as db:
            db.execute("INSERT INTO punishments(guild_id,user_id,reason,days,issued_by) VALUES(?,?,?,?,?)",(guild.id,member.id,reason,days,issuer.id if issuer else self.bot.user.id))
        await self.log(guild,f"⏱️ {member.mention} timed out for **{days} day(s)**. Reason: {reason}")
        return days
    async def create_ticket(self,interaction,kind):
        guild,member=interaction.guild,interaction.user
        if not guild or not isinstance(member,discord.Member): await interaction.response.send_message("Tickets can only be opened in the server.",ephemeral=True); return
        key=(guild.id,member.id,kind)
        async with self.lock(key):
            with connect_db() as db: old=db.execute("SELECT channel_id FROM tickets WHERE guild_id=? AND user_id=? AND ticket_type=? AND status='open'",key).fetchone()
            if old:
                await self.blocked(guild,member,kind); await interaction.response.send_message(f"You already have an open {kind} ticket: <#{old[0]}>",ephemeral=True); return
            category=guild.get_channel(TICKET_CATEGORY_ID)
            if not isinstance(category,discord.CategoryChannel): await interaction.response.send_message("Ticket category missing. Ask an admin to run `/ticket setup`.",ephemeral=True); return
            overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False),member:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,attach_files=True,embed_links=True)}
            if guild.me: overwrites[guild.me]=discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,manage_channels=True)
            for rid in {MODERATOR_ROLE_ID,*ADMIN_ROLE_IDS}:
                role=guild.get_role(rid)
                if role: overwrites[role]=discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,manage_messages=True)
            with connect_db() as db:
                db.execute("INSERT OR IGNORE INTO counters VALUES(?,?,0)",(guild.id,kind)); db.execute("UPDATE counters SET last_number=last_number+1 WHERE guild_id=? AND ticket_type=?",(guild.id,kind)); number=db.execute("SELECT last_number FROM counters WHERE guild_id=? AND ticket_type=?",(guild.id,kind)).fetchone()[0]
                try:
                    channel=await guild.create_text_channel(f"{kind}-{clean_name(member.display_name)}-{number:03d}",category=category,overwrites=overwrites,topic=f"{kind.title()} ticket #{number:03d}; owner {member.id}",reason=f"Ticket opened by {member} ({member.id})")
                except discord.Forbidden: await interaction.response.send_message("I need Manage Channels and permission to view/send in the ticket category.",ephemeral=True); return
                except discord.HTTPException as exc: await interaction.response.send_message(f"Discord couldn't create the ticket: {exc}",ephemeral=True); return
                db.execute("INSERT INTO tickets(channel_id,guild_id,user_id,ticket_type,number,status) VALUES(?,?,?,?,?,'open')",(channel.id,guild.id,member.id,kind,number))
            report=kind=="report"
            embed=discord.Embed(title="🚩 Report Ticket" if report else "💡 Suggestion Ticket",description=(f"Hello {member.mention}. Describe the incident and include any relevant evidence. This channel is private to you and staff." if report else f"Hello {member.mention}! Share your suggestion below. Staff will review it soon."),color=discord.Color.orange() if report else discord.Color.green())
            embed.add_field(name="Ticket",value=f"{kind.title()} #{number:03d}",inline=True); embed.add_field(name="Opened by",value=member.mention,inline=True)
            await channel.send(content=f"{member.mention} <@&{MODERATOR_ROLE_ID}>",embed=embed,view=TicketActionsView(),allowed_mentions=discord.AllowedMentions(users=[member],roles=[discord.Object(id=MODERATOR_ROLE_ID)]))
            await interaction.response.send_message(f"Your {kind} ticket is ready: {channel.mention}",ephemeral=True); await self.log(guild,f"📩 {member.mention} opened **{kind.title()} #{number:03d}**: {channel.mention}")
    async def close_ticket(self,interaction):
        if not isinstance(interaction.user,discord.Member) or not is_staff(interaction.user): await interaction.response.send_message("Only moderators and admins can close tickets.",ephemeral=True); return
        with connect_db() as db:
            row=db.execute("SELECT * FROM tickets WHERE channel_id=? AND status='open'",(interaction.channel_id,)).fetchone()
            if row: db.execute("UPDATE tickets SET status='closed',closed_at=CURRENT_TIMESTAMP,closed_by=? WHERE channel_id=?",(interaction.user.id,interaction.channel_id))
        if not row: await interaction.response.send_message("This is not an open ticket.",ephemeral=True); return
        await interaction.response.send_message(f"Ticket closed by {interaction.user.mention}. Channel deletion in 10 seconds."); await self.log(interaction.guild,f"🔒 {interaction.user.mention} closed **{row['ticket_type'].title()} #{row['number']:03d}** for <@{row['user_id']}>")
        await asyncio.sleep(10)
        try: await interaction.channel.delete(reason=f"Ticket closed by {interaction.user} ({interaction.user.id})")
        except discord.HTTPException: pass
    async def confirm_abuse(self,interaction):
        with connect_db() as db:
            row=db.execute("SELECT user_id FROM tickets WHERE channel_id=? AND status='open'",(interaction.channel_id,)).fetchone()

        owner_id = row["user_id"] if row else None
        channel = interaction.channel
        if (
            owner_id is None
            and isinstance(channel, discord.TextChannel)
            and channel.category_id == TICKET_CATEGORY_ID
            and channel.topic
        ):
            # Railway's local filesystem may reset SQLite on redeploy.
            # Ticket channels keep their owner ID in the topic so staff
            # controls can still work if that database row is missing.
            match = re.search(r"owner\s+(\d+)", channel.topic, re.IGNORECASE)
            if match:
                owner_id = int(match.group(1))

        target = interaction.guild.get_member(owner_id) if owner_id else None
        if owner_id and target is None:
            try:
                target = await interaction.guild.fetch_member(owner_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                target = None
        if not target:
            await interaction.response.send_message(
                "I couldn't identify the ticket owner. Check the channel topic and make sure the member is still in the server.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(f"Confirm a timeout for {target.mention}? Duration progresses 1, 3, 7, 14, then 28 days.",view=AbuseConfirmView(self,target),ephemeral=True)
    @app_commands.command(name="ticket",description="Ticket administration")
    @app_commands.guild_only()
    @app_commands.choices(action=[app_commands.Choice(name=x,value=x) for x in ("setup","close","punish","history")])
    async def ticket_command(self,interaction:discord.Interaction,action:app_commands.Choice[str],member:Optional[discord.Member]=None,reason:Optional[str]=None):
        if action.value=="setup": await self.setup_panel(interaction); return
        if action.value=="close": await self.close_ticket(interaction); return
        if not isinstance(interaction.user,discord.Member) or not is_staff(interaction.user): await interaction.response.send_message("Only moderators and admins can use this action.",ephemeral=True); return
        if action.value=="punish":
            if not member or not reason: await interaction.response.send_message("Provide a member and reason.",ephemeral=True); return
            days=await self.apply_timeout(interaction.guild,member,interaction.user,reason)
            if days is None:
                await interaction.response.send_message("Discord rejected the timeout. Check the bot's Moderate Members permission and role hierarchy; this failed attempt was not added to the escalation history.",ephemeral=True)
            else:
                await interaction.response.send_message(f"{member.mention} received a {days}-day timeout.",ephemeral=True)
            return
        if not member: await interaction.response.send_message("Choose a member.",ephemeral=True); return
        with connect_db() as db:
            tickets=db.execute("SELECT ticket_type,number,status,created_at FROM tickets WHERE guild_id=? AND user_id=? ORDER BY created_at DESC LIMIT 8",(interaction.guild_id,member.id)).fetchall()
            ps=db.execute("SELECT days,reason,created_at FROM punishments WHERE guild_id=? AND user_id=? ORDER BY created_at DESC LIMIT 8",(interaction.guild_id,member.id)).fetchall()
            ev=db.execute("SELECT event_type,details,created_at FROM abuse_events WHERE guild_id=? AND user_id=? ORDER BY created_at DESC LIMIT 8",(interaction.guild_id,member.id)).fetchall()
        lines=[f"**History for {member.mention}**"]+[f"• {x['ticket_type'].title()} #{x['number']:03d}: {x['status']} ({x['created_at']})" for x in tickets]+[f"• Timeout {x['days']}d: {x['reason']} ({x['created_at']})" for x in ps]+[f"• {x['event_type']}: {x['details']} ({x['created_at']})" for x in ev]
        await interaction.response.send_message("\n".join(lines)[:1900],ephemeral=True)
    async def setup_panel(self,interaction):
        user=interaction.user
        if not isinstance(user,discord.Member) or not (user.guild_permissions.administrator or any(r.id in ADMIN_ROLE_IDS for r in user.roles)): await interaction.response.send_message("Only server admins or configured admin roles can set up the panel.",ephemeral=True); return
        guild=interaction.guild; tc=guild.get_channel(TICKET_CATEGORY_ID); lc=guild.get_channel(LOG_CATEGORY_ID)
        if not isinstance(tc,discord.CategoryChannel) or not isinstance(lc,discord.CategoryChannel): await interaction.response.send_message("A configured category ID does not resolve in this server.",ephemeral=True); return
        try:
            panel=discord.utils.get(tc.text_channels,name="ticket-panel") or await guild.create_text_channel("ticket-panel",category=tc,reason="Ticket setup")
            logs=discord.utils.get(lc.text_channels,name="ticket-logs") or await guild.create_text_channel("ticket-logs",category=lc,reason="Ticket setup")
            with connect_db() as db: db.execute("INSERT INTO settings VALUES(?,?,?) ON CONFLICT(guild_id) DO UPDATE SET panel_channel_id=excluded.panel_channel_id,log_channel_id=excluded.log_channel_id",(guild.id,panel.id,logs.id))
            async for msg in panel.history(limit=50):
                if msg.author.id==self.bot.user.id and msg.embeds and (msg.embeds[0].title or "").startswith(("✨ SECRET CULT OF BAKCHODS", "🏴‍☠️ SCB TICKETS")):
                    await msg.edit(embed=make_panel_embed(),view=TicketPanelView(),attachments=[discord.File(PANEL_IMAGE_PATH,filename="ticket_banner.png")])
                    break
            else:
                await panel.send(embed=make_panel_embed(),view=TicketPanelView(),file=discord.File(PANEL_IMAGE_PATH,filename="ticket_banner.png"))
        except discord.Forbidden: await interaction.response.send_message("I need Manage Channels, Send Messages, Embed Links, and Read Message History.",ephemeral=True); return
        await interaction.response.send_message(f"Ticket panel ready in {panel.mention}; logs go to {logs.mention}.",ephemeral=True)

class AbuseConfirmView(discord.ui.View):
    def __init__(self,cog,target): super().__init__(timeout=60); self.cog=cog; self.target=target
    @discord.ui.button(label="Confirm abuse and timeout",style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        if not isinstance(interaction.user,discord.Member) or not is_staff(interaction.user): await interaction.response.send_message("Only moderators and admins can confirm abuse.",ephemeral=True); return
        await interaction.response.defer(ephemeral=True)
        with connect_db() as db: db.execute("INSERT INTO abuse_events(guild_id,user_id,event_type,details) VALUES(?,?,?,?)",(interaction.guild_id,self.target.id,"confirmed_abuse",f"Confirmed by {interaction.user.id}"))
        days=await self.cog.apply_timeout(interaction.guild,self.target,interaction.user,"Confirmed ticket abuse")
        if days is None:
            await interaction.edit_original_response(content="Abuse was recorded, but Discord rejected the timeout. Check the bot's Moderate Members permission and role hierarchy. This failed attempt did not advance the escalation.",view=None)
        else:
            await interaction.edit_original_response(content=f"Confirmed. {self.target.mention} received a {days}-day timeout.",view=None)

async def setup(bot:commands.Bot): await bot.add_cog(TicketCog(bot))

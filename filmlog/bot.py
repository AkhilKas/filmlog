"""Discord bot: tell it what you watched, and it lands in the same queue as the CLI.

Only answers its owner (DISCORD_OWNER_ID), in DMs or in one channel (DISCORD_CHANNEL_ID).
Run with `filmlog bot`; see the README for setup.

Optional schedules:
  LETTERBOXD_USERNAME   read your public diary feed every few hours, so films logged directly on
                        Letterboxd count as watched (and leave the queue)
  FILMLOG_EXPORT_DAY    e.g. sun: DM the import CSV every week on that day, at FILMLOG_EXPORT_TIME (18:00)
"""
import asyncio
import datetime as dt
import io
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import discord
from discord.ext import tasks

from zoneinfo import ZoneInfo

from .db import FilmDB, default_db_path, parse_date, today
from .letterboxd import feed_url, fetch_feed

log = logging.getLogger("filmlog.bot")

ANSWER_TIMEOUT = 300  # seconds to wait for the answer to a clarifying question
MAX_UPLOAD = 50 * 1024 * 1024
DISCORD_LIMIT = 2000
FEED_SYNC_HOURS = 6
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

HELP = """**filmlog**: tell me what you watched, e.g. `watched Heat yesterday and Dune on Saturday`.
No day mentioned means today. Each film I add gets a **Change date** button.

`!queue`: films waiting to upload
`!date <tmdb_id> <date>`: change a diary date (YYYY-MM-DD, today, yesterday)
`!remove <tmdb_id>`: take a film out of the queue
`!export`: get the Letterboxd import CSV (marks those films as exported)
`!sync`: check your Letterboxd diary now for films you logged there directly
`!seed` with your Letterboxd export ZIP attached: load your history
`!help`: this message"""


@dataclass
class Reply:
    text: str
    file: tuple[str, bytes] | None = None  # (filename, content)
    after_send: Callable[[FilmDB], None] | None = None  # runs only once the message was delivered


def fmt_day(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return f"{d:%a} {d.day} {d:%b %Y}"  # Sat 12 Dec 2026


def _tmdb_id(value: str) -> int | None:
    return int(value) if value.isdigit() else None


def run_command(db: FilmDB, text: str) -> Reply:
    """Handle a `!command` message. Pure function of the database, so it's testable without Discord."""
    cmd, *args = text[1:].split()
    cmd = cmd.lower()

    if cmd in ("help", "start", "commands"):
        return Reply(HELP)

    if cmd == "queue":
        rows = db.pending()
        if not rows:
            return Reply("Queue is empty.")
        lines = [f"`{r['tmdb_id']}` {r['title']} ({r['year']}): {fmt_day(r['watched_date'])}" for r in rows]
        return Reply(f"**{len(rows)} waiting to upload**\n" + "\n".join(lines))

    if cmd == "remove":
        if len(args) != 1 or _tmdb_id(args[0]) is None:
            return Reply("Usage: `!remove <tmdb_id>` (see `!queue` for ids)")
        return Reply("Removed." if db.remove(_tmdb_id(args[0])) else "That film isn't in the pending queue.")

    if cmd == "date":
        if len(args) != 2 or _tmdb_id(args[0]) is None:
            return Reply("Usage: `!date <tmdb_id> <YYYY-MM-DD|today|yesterday>` (see `!queue` for ids)")
        return Reply(apply_date_fix(db, _tmdb_id(args[0]), args[1]))

    if cmd == "export":
        csv_text, ids = db.export_csv()
        if not ids:
            return Reply("Nothing pending.")
        return Reply(
            f"{len(ids)} film{'s' if len(ids) != 1 else ''}. Upload it at https://letterboxd.com/import/ and check "
            "the matches before confirming. These are now marked as exported.",
            file=(f"letterboxd_queue_{today().isoformat()}.csv", csv_text.encode("utf-8")),
            after_send=lambda fresh_db: fresh_db.mark_exported(ids),
        )

    if cmd == "seed":
        return Reply("Attach your Letterboxd export ZIP to the `!seed` message.")

    return Reply(f"I don't know `!{cmd}`. Try `!help`.")


def apply_date_fix(db: FilmDB, tmdb_id: int, value: str) -> str:
    try:
        title = db.set_date(tmdb_id, value)
    except ValueError as e:
        return f"Not changed: {e}."
    if title is None:
        return "That film isn't in the pending queue (already exported or removed)."
    return f"{title}: diary date is now **{fmt_day(parse_date(value).isoformat())}**."


def queued_summary(queued: list[dict]) -> str:
    """What was actually queued, with dates as filmlog stored them, regardless of how the model phrased it."""
    if not queued:
        return ""
    lines = [f"• {q['title']} ({q['year']}): **{fmt_day(q['watched_date'])}**" for q in queued]
    return "**Added to your queue**\n" + "\n".join(lines)


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > 0 else limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks + [text] if text else chunks


def export_schedule(day: str | None, time: str | None) -> tuple[int, dt.time] | None:
    """(weekday, time of day in FILMLOG_TZ) for the weekly export, or None when it's off."""
    day = (day or "").strip().lower()[:3]
    if day in ("", "off", "no"):
        return None
    if day not in DAYS:
        raise ValueError(f"FILMLOG_EXPORT_DAY should be a weekday like sun, not {day!r}")
    try:
        at = dt.time.fromisoformat((time or "18:00").strip())
    except ValueError:
        raise ValueError(f"FILMLOG_EXPORT_TIME should look like 18:00, not {time!r}") from None
    tz = os.environ.get("FILMLOG_TZ")
    # Same clock as today(): FILMLOG_TZ, else this computer's time zone.
    return DAYS.index(day), at.replace(tzinfo=ZoneInfo(tz) if tz else dt.datetime.now().astimezone().tzinfo)


def cleared_note(titles: list[str]) -> str:
    return "Already in your Letterboxd diary, so I took " + ", ".join(titles) + " out of the queue."


class FilmBot(discord.Client):
    def __init__(
        self,
        owner_id: int,
        channel_id: int | None = None,
        db_factory=FilmDB,
        agent_factory=None,
        letterboxd_user: str | None = None,
        schedule: tuple[int, dt.time] | None = None,
    ):
        intents = discord.Intents.default()
        # Reading messages in a server channel needs the Message Content intent; DMs don't.
        intents.message_content = channel_id is not None
        super().__init__(intents=intents)
        self.owner_id = owner_id
        self.channel_id = channel_id
        self.db_factory = db_factory
        self.agent_factory = agent_factory
        self.work_lock = asyncio.Lock()  # one request at a time: the queue is small and order matters
        self.answers: dict[int, asyncio.Future] = {}  # channel id -> pending clarifying question
        self.letterboxd_user = letterboxd_user
        self.fetch_feed = fetch_feed
        self.schedule = schedule

    # ---------- lifecycle ----------

    async def setup_hook(self):
        self.heartbeat.start()
        if self.letterboxd_user:
            self.feed_sync.start()
        if self.schedule:
            self.weekly_export.change_interval(time=self.schedule[1])
            self.weekly_export.start()

    async def on_ready(self):
        where = f"DMs and channel {self.channel_id}" if self.channel_id else "DMs"
        log.info("Logged in as %s; answering user %s in %s", self.user, self.owner_id, where)

    @tasks.loop(hours=12)
    async def heartbeat(self):
        try:
            await asyncio.to_thread(self.with_db, lambda db: db.heartbeat())
            log.info("Heartbeat written")
        except Exception:
            log.exception("Heartbeat failed")

    @tasks.loop(hours=FEED_SYNC_HOURS)
    async def feed_sync(self):
        async with self.work_lock:
            await self.sync_and_report()

    @tasks.loop(hours=24)  # the real time of day is set in setup_hook
    async def weekly_export(self):
        if today().weekday() != self.schedule[0]:
            return
        async with self.work_lock:
            await self.send_weekly_export()

    async def sync_and_report(self, quiet: bool = True) -> str:
        """Pull the diary feed into the database. Tells the owner if that took films out of the queue."""
        try:
            entries = await asyncio.to_thread(self.fetch_feed, self.letterboxd_user)
            added, cleared = await asyncio.to_thread(self.with_db, lambda db: db.sync_watched(entries))
        except Exception as e:
            log.exception("Letterboxd feed sync failed")
            return f"Couldn't read your Letterboxd diary feed: {e}"
        log.info("Feed sync: %d entries, %d new to history, %d cleared from queue", len(entries), added, len(cleared))
        if cleared and quiet:
            await self.dm_owner(cleared_note(cleared))
        parts = [f"Checked your last {len(entries)} diary entries: {added} new to your history."]
        if cleared:
            parts.append(cleared_note(cleared))
        return " ".join(parts)

    async def send_weekly_export(self):
        try:
            if self.letterboxd_user:  # first catch films already logged on Letterboxd, so they aren't uploaded twice
                await self.sync_and_report()
            reply = await asyncio.to_thread(self.with_db, lambda db: run_command(db, "!export"))
            if reply.file is None:
                log.info("Weekly export: nothing pending")
                return
            await self.dm_owner("**Weekly export**\n" + reply.text, file=reply.file)
            await asyncio.to_thread(self.with_db, reply.after_send)  # only once the file was delivered
        except Exception:
            log.exception("Weekly export failed")

    async def dm_owner(self, text: str, file: tuple[str, bytes] | None = None):
        owner = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
        attachment = discord.File(io.BytesIO(file[1]), filename=file[0]) if file else None
        await owner.send(text, file=attachment)

    def with_db(self, fn):
        """A fresh connection per request: nothing to go stale on a bot that runs for weeks."""
        with self.db_factory() as db:
            return fn(db)

    # ---------- messages ----------

    def allowed(self, message) -> bool:
        if message.author.bot or message.author.id != self.owner_id:
            return False
        if isinstance(message.channel, discord.DMChannel):
            return True
        return self.channel_id is not None and message.channel.id == self.channel_id

    async def on_message(self, message):
        if not self.allowed(message):
            return
        pending = self.answers.get(message.channel.id)
        if pending and not pending.done():
            pending.set_result(message.content)  # the answer to a question the agent is waiting on
            return
        text = message.content.strip()
        if not text:
            return
        async with self.work_lock:
            try:
                if text.lower().startswith("!seed"):
                    await self.seed(message)
                elif text.lower().split()[0] == "!sync":
                    await self.sync_command(message)
                elif text.startswith("!"):
                    await self.command(message, text)
                else:
                    await self.chat(message, text)
            except Exception as e:
                log.exception("Request failed")
                await message.channel.send(f"Something went wrong: {e}")

    async def command(self, message, text: str):
        async with message.channel.typing():
            reply = await asyncio.to_thread(self.with_db, lambda db: run_command(db, text))
        file = discord.File(io.BytesIO(reply.file[1]), filename=reply.file[0]) if reply.file else None
        await message.channel.send(reply.text, file=file)
        if reply.after_send:
            await asyncio.to_thread(self.with_db, reply.after_send)

    async def sync_command(self, message):
        if not self.letterboxd_user:
            await message.channel.send("Set LETTERBOXD_USERNAME on the bot's server to read your diary feed.")
            return
        async with message.channel.typing():
            text = await self.sync_and_report(quiet=False)
        await message.channel.send(text)

    async def seed(self, message):
        files = [a for a in message.attachments if a.filename.lower().endswith((".zip", ".csv"))]
        if not files:
            await message.channel.send("Attach your Letterboxd export ZIP (or a CSV) to the `!seed` message.")
            return
        lines = []
        async with message.channel.typing():
            for attachment in files:
                if attachment.size > MAX_UPLOAD:
                    lines.append(f"{attachment.filename}: too large, skipped.")
                    continue
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / Path(attachment.filename).name
                    await attachment.save(path)
                    added = await asyncio.to_thread(self.with_db, lambda db: db.seed(path))
                lines.append(f"{attachment.filename}: {added} new films.")
            total = await asyncio.to_thread(self.with_db, lambda db: db.count_logged())
        await message.channel.send("\n".join(lines) + f"\nHistory now holds {total} films.")

    async def chat(self, message, text: str):
        loop = asyncio.get_running_loop()
        channel = message.channel

        def ask(question: str) -> str:  # called from the agent's worker thread
            return asyncio.run_coroutine_threadsafe(self.ask(channel, question), loop).result()

        async with channel.typing():
            reply, queued = await asyncio.to_thread(self.run_agent, text, ask)
        body = "\n\n".join(part for part in (reply, queued_summary(queued)) if part) or "Done."
        chunks = split_message(body)
        for chunk in chunks[:-1]:
            await channel.send(chunk)
        await channel.send(chunks[-1], view=DateFixView(self, queued) if queued else None)

    def run_agent(self, text: str, ask) -> tuple[str, list[dict]]:
        from google.genai import errors as genai_errors

        from .agent import FilmAgent

        make_agent = self.agent_factory or FilmAgent
        with self.db_factory() as db:
            agent = make_agent(db, ask=ask, dates_from_chat=True)
            try:
                return agent.handle(text), agent.queued
            except genai_errors.APIError as e:
                return f"Gemini API error ({e.code}): {e.message}", agent.queued

    async def ask(self, channel, question: str) -> str:
        fut = asyncio.get_running_loop().create_future()
        self.answers[channel.id] = fut  # registered before sending, so a fast reply isn't missed
        try:
            await channel.send(question)
            return await asyncio.wait_for(fut, ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            await channel.send("No answer, so I've skipped that one.")
            return "(The user did not answer. Skip this film.)"
        finally:
            self.answers.pop(channel.id, None)


class DateFixView(discord.ui.View):
    """One "Change date" button per film just queued."""

    def __init__(self, bot: FilmBot, queued: list[dict]):
        super().__init__(timeout=24 * 3600)
        for film in queued[:25]:  # Discord's limit per message
            self.add_item(DateFixButton(bot, film))


class DateFixButton(discord.ui.Button):
    def __init__(self, bot: FilmBot, film: dict):
        super().__init__(label=f"Change date: {film['title']}"[:80], style=discord.ButtonStyle.secondary)
        self.filmbot = bot
        self.film = film

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.filmbot.owner_id:
            await interaction.response.send_message("Only the owner can change dates.", ephemeral=True)
            return
        await interaction.response.send_modal(DateModal(self.filmbot, self.film))


class DateModal(discord.ui.Modal):
    def __init__(self, bot: FilmBot, film: dict):
        super().__init__(title=f"Diary date: {film['title']}"[:45])
        self.filmbot = bot
        self.film = film
        self.day = discord.ui.TextInput(
            label="Watched on (YYYY-MM-DD, today, yesterday)", default=film["watched_date"], max_length=10
        )
        self.add_item(self.day)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)  # Discord wants an answer within 3 seconds
        async with self.filmbot.work_lock:
            text = await asyncio.to_thread(
                self.filmbot.with_db, lambda db: apply_date_fix(db, self.film["tmdb_id"], self.day.value)
            )
        await interaction.followup.send(text)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    missing = [k for k in ("DISCORD_TOKEN", "DISCORD_OWNER_ID") if not os.environ.get(k)]
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        missing.append("GEMINI_API_KEY")
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} to run the bot (see README, 'Discord bot').")
    owner, channel = os.environ["DISCORD_OWNER_ID"], os.environ.get("DISCORD_CHANNEL_ID")
    if not owner.isdigit() or (channel and not channel.isdigit()):
        raise SystemExit("DISCORD_OWNER_ID and DISCORD_CHANNEL_ID must be numeric Discord ids.")
    letterboxd_user = os.environ.get("LETTERBOXD_USERNAME", "").strip() or None
    try:
        if letterboxd_user:
            feed_url(letterboxd_user)
        schedule = export_schedule(os.environ.get("FILMLOG_EXPORT_DAY"), os.environ.get("FILMLOG_EXPORT_TIME"))
    except ValueError as e:
        raise SystemExit(str(e)) from None
    if not os.environ.get("FILMLOG_DATABASE_URL"):
        log.warning("FILMLOG_DATABASE_URL is not set: using the local file %s", default_db_path())

    with FilmDB() as db:  # fail fast if the database is unreachable; also creates the tables
        log.info("Database: %s (%d films in history)", db.location, db.count_logged())
    if letterboxd_user:
        log.info("Reading %s every %d hours", feed_url(letterboxd_user), FEED_SYNC_HOURS)
    if schedule:
        log.info("Weekly export: every %s at %s (%s)", DAYS[schedule[0]], schedule[1].strftime("%H:%M"), schedule[1].tzinfo)

    # filmlog never joins voice channels, so the optional voice libraries aren't needed.
    discord.VoiceClient.warn_nacl = False
    discord.VoiceClient.warn_dave = False
    try:
        FilmBot(
            int(owner), int(channel) if channel else None, letterboxd_user=letterboxd_user, schedule=schedule
        ).run(os.environ["DISCORD_TOKEN"], log_handler=None)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            f"Discord refused to connect: reading messages in channel {channel} needs the Message Content Intent.\n"
            "Turn it on at https://discord.com/developers/applications -> your app -> Bot -> "
            "Privileged Gateway Intents -> Message Content Intent -> Save Changes.\n"
            "Or remove DISCORD_CHANNEL_ID to use the bot in DMs only (DMs don't need it)."
        ) from None
    except discord.LoginFailure:
        raise SystemExit(
            "Discord rejected DISCORD_TOKEN. On the app's Bot page, use Reset Token and update DISCORD_TOKEN."
        ) from None

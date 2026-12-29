import asyncio
import datetime as dt

import pytest

from filmlog import bot as bot_mod
from filmlog.bot import FilmBot, apply_date_fix, queued_summary, run_command, split_message
from filmlog.db import FilmDB

OWNER, STRANGER, CHANNEL = 1, 2, 10


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


@pytest.fixture
def db(db_path):
    with FilmDB(db_path) as database:
        yield database


# ---------- commands (no Discord involved) ----------

def test_queue_command(db):
    assert run_command(db, "!queue").text == "Queue is empty."
    db.enqueue(949, "Heat", 1995, watched_date="2026-12-12")
    text = run_command(db, "!queue").text
    assert "`949` Heat (1995): Sat 12 Dec 2026" in text


def test_remove_command(db):
    db.enqueue(949, "Heat", 1995)
    assert run_command(db, "!remove 949").text == "Removed."
    assert "isn't in the pending queue" in run_command(db, "!remove 949").text
    assert run_command(db, "!remove heat").text.startswith("Usage")


def test_date_command(db):
    db.enqueue(949, "Heat", 1995)
    assert "Sat 12 Dec 2026" in run_command(db, "!date 949 2026-12-12").text
    assert db.pending()[0]["watched_date"] == "2026-12-12"
    assert run_command(db, "!date 949").text.startswith("Usage")
    assert run_command(db, "!date 949 2999-01-01").text.startswith("Not changed")


def test_export_command_marks_only_after_sending(db):
    assert run_command(db, "!export").text == "Nothing pending."
    db.enqueue(949, "Heat", 1995, watched_date="2026-12-12")
    reply = run_command(db, "!export")
    name, content = reply.file
    assert name.startswith("letterboxd_queue_") and name.endswith(".csv")
    assert b"Heat,1995,949,2026-12-12" in content
    assert len(db.pending()) == 1  # not yet: the file hasn't reached Discord
    reply.after_send(db)
    assert db.pending() == []


def test_unknown_and_help_commands(db):
    assert "!queue" in run_command(db, "!help").text
    assert "don't know" in run_command(db, "!frobnicate").text


def test_apply_date_fix_for_missing_film(db):
    assert "isn't in the pending queue" in apply_date_fix(db, 949, "2026-12-12")


def test_queued_summary_shows_stored_dates():
    summary = queued_summary([{"tmdb_id": 949, "title": "Heat", "year": 1995, "watched_date": "2026-12-12"}])
    assert summary == "**Added to your queue**\n• Heat (1995): **Sat 12 Dec 2026**"
    assert queued_summary([]) == ""


def test_split_message_respects_discord_limit():
    lines = "\n".join(f"line {i}" for i in range(1000))
    chunks = split_message(lines, limit=100)
    assert all(len(c) <= 100 for c in chunks)
    assert "\n".join(chunks) == lines


# ---------- the bot, with stand-ins for Discord ----------

class Author:
    def __init__(self, user_id, bot=False):
        self.id, self.bot = user_id, bot


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Channel:
    def __init__(self, channel_id=CHANNEL):
        self.id = channel_id
        self.sent = []  # (content, kwargs)

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))

    def typing(self):
        return Typing()


class Message:
    def __init__(self, content, author=OWNER, channel=None, attachments=()):
        self.content = content
        self.author = Author(author)
        self.channel = channel or Channel()
        self.attachments = list(attachments)


class ScriptedAgent:
    """Stands in for FilmAgent: optionally asks one question, then queues Heat on the date it's given."""

    created = []

    def __init__(self, db, ask, dates_from_chat):
        self.db, self.ask, self.dates_from_chat = db, ask, dates_from_chat
        self.queued = []
        ScriptedAgent.created.append(self)

    def handle(self, text):
        self.text = text
        if "Oldboy" in text:
            self.answer = self.ask("Which Oldboy: 2003 or 2013?")
            return f"Got it: {self.answer}"
        result = self.db.enqueue(949, "Heat", 1995, watched_date="2026-12-12")
        self.queued.append(result)
        return "Heat (1995): queued"


@pytest.fixture
def filmbot(db_path):
    ScriptedAgent.created = []
    return FilmBot(OWNER, CHANNEL, db_factory=lambda: FilmDB(db_path), agent_factory=ScriptedAgent)


async def test_ignores_other_people_and_channels(filmbot):
    stranger = Message("!queue", author=STRANGER)
    elsewhere = Message("!queue", channel=Channel(99))
    await filmbot.on_message(stranger)
    await filmbot.on_message(elsewhere)
    assert stranger.channel.sent == [] and elsewhere.channel.sent == []


async def test_command_reply(filmbot):
    msg = Message("!queue")
    await filmbot.on_message(msg)
    assert msg.channel.sent[0][0] == "Queue is empty."


async def test_chat_queues_and_offers_date_buttons(filmbot, db_path):
    msg = Message("watched Heat on Saturday")
    await filmbot.on_message(msg)
    agent = ScriptedAgent.created[0]
    assert agent.dates_from_chat is True and agent.text == "watched Heat on Saturday"

    content, kwargs = msg.channel.sent[-1]
    assert "Heat (1995): queued" in content
    assert "Heat (1995): **Sat 12 Dec 2026**" in content
    view = kwargs["view"]
    assert [b.label for b in view.children] == ["Change date: Heat"]
    with FilmDB(db_path) as db:
        assert db.pending()[0]["watched_date"] == "2026-12-12"


async def test_clarifying_question_round_trip(filmbot):
    channel = Channel()
    task = asyncio.create_task(filmbot.on_message(Message("watched Oldboy", channel=channel)))
    for _ in range(200):  # wait until the bot has asked
        if channel.sent:
            break
        await asyncio.sleep(0.01)
    assert channel.sent[0][0] == "Which Oldboy: 2003 or 2013?"

    await filmbot.on_message(Message("2003", channel=channel))  # the answer, not a new request
    await asyncio.wait_for(task, 5)
    assert ScriptedAgent.created[0].answer == "2003"
    assert len(ScriptedAgent.created) == 1
    assert channel.sent[-1][0] == "Got it: 2003"


async def test_unanswered_question_times_out(filmbot, monkeypatch):
    monkeypatch.setattr(bot_mod, "ANSWER_TIMEOUT", 0.05)
    channel = Channel()
    await asyncio.wait_for(filmbot.on_message(Message("watched Oldboy", channel=channel)), 5)
    texts = [c for c, _ in channel.sent]
    assert "No answer, so I've skipped that one." in texts
    assert ScriptedAgent.created[0].answer.startswith("(The user did not answer")


async def test_export_sends_file_then_marks_exported(filmbot, db_path):
    with FilmDB(db_path) as db:
        db.enqueue(949, "Heat", 1995)
    msg = Message("!export")
    await filmbot.on_message(msg)
    _, kwargs = msg.channel.sent[0]
    assert kwargs["file"].filename.endswith(".csv")
    with FilmDB(db_path) as db:
        assert db.pending() == []


async def test_export_failure_keeps_films_pending(filmbot, db_path):
    with FilmDB(db_path) as db:
        db.enqueue(949, "Heat", 1995)

    class BrokenChannel(Channel):
        async def send(self, content=None, **kwargs):
            if "file" in kwargs:
                raise RuntimeError("upload failed")
            await super().send(content, **kwargs)

    msg = Message("!export", channel=BrokenChannel())
    await filmbot.on_message(msg)
    assert "Something went wrong" in msg.channel.sent[-1][0]
    with FilmDB(db_path) as db:
        assert len(db.pending()) == 1  # still there to export again


async def test_seed_from_attachment(filmbot, db_path, tmp_path):
    source = tmp_path / "watched.csv"
    source.write_text("Date,Name,Year\n2024-01-01,Heat,1995\n")

    class Attachment:
        filename, size = "watched.csv", source.stat().st_size

        async def save(self, path):
            path.write_bytes(source.read_bytes())

    msg = Message("!seed", attachments=[Attachment()])
    await filmbot.on_message(msg)
    assert msg.channel.sent[-1][0] == "watched.csv: 1 new films.\nHistory now holds 1 films."


async def test_heartbeat_writes(filmbot, db_path):
    await filmbot.heartbeat.coro(filmbot)
    with FilmDB(db_path) as db:
        assert db._count("heartbeat") == 1


# ---------- startup errors ----------

@pytest.fixture
def bot_env(monkeypatch, tmp_path):
    monkeypatch.delenv("FILMLOG_DATABASE_URL", raising=False)
    monkeypatch.setenv("FILMLOG_DB", str(tmp_path / "bot.db"))
    for key, value in {"DISCORD_TOKEN": "t", "DISCORD_OWNER_ID": "1", "GEMINI_API_KEY": "g"}.items():
        monkeypatch.setenv(key, value)


def test_missing_message_content_intent_explains_the_fix(bot_env, monkeypatch):
    import discord

    monkeypatch.setenv("DISCORD_CHANNEL_ID", "10")

    def refuse(self, token, **kwargs):
        raise discord.PrivilegedIntentsRequired(None)

    monkeypatch.setattr(FilmBot, "run", refuse)
    with pytest.raises(SystemExit, match="Message Content Intent") as exc:
        bot_mod.main()
    assert "remove DISCORD_CHANNEL_ID" in str(exc.value)


def test_bad_token_explains_the_fix(bot_env, monkeypatch):
    import discord

    def reject(self, token, **kwargs):
        raise discord.LoginFailure("Improper token has been passed.")

    monkeypatch.setattr(FilmBot, "run", reject)
    with pytest.raises(SystemExit, match="Reset Token"):
        bot_mod.main()


# ---------- diary feed sync and the weekly export ----------

def test_export_schedule():
    assert bot_mod.export_schedule(None, None) is None
    assert bot_mod.export_schedule("off", "18:00") is None
    day, at = bot_mod.export_schedule("Sunday", None)
    assert day == 6 and (at.hour, at.minute) == (18, 0) and at.tzinfo is not None
    assert bot_mod.export_schedule("sun", "09:30")[1].hour == 9
    with pytest.raises(ValueError):
        bot_mod.export_schedule("someday", None)
    with pytest.raises(ValueError):
        bot_mod.export_schedule("sun", "6pm")


FEED_ENTRIES = [{"title": "Heat", "year": 1995, "tmdb_id": 949, "watched_date": "2026-12-12"}]


@pytest.fixture
def scheduled_bot(db_path):
    bot = FilmBot(OWNER, CHANNEL, db_factory=lambda: FilmDB(db_path), letterboxd_user="someone",
                  schedule=(6, dt.time(18)))
    bot.fetch_feed = lambda username: FEED_ENTRIES
    bot.dms = []

    async def dm_owner(text, file=None):
        bot.dms.append((text, file))

    bot.dm_owner = dm_owner
    return bot


async def test_sync_command_reports_and_clears_queue(scheduled_bot, db_path):
    with FilmDB(db_path) as db:
        db.enqueue(949, "Heat", 1995)
    msg = Message("!sync")
    await scheduled_bot.on_message(msg)
    text = msg.channel.sent[-1][0]
    assert "1 new to your history" in text and "took Heat out of the queue" in text
    assert scheduled_bot.dms == []  # answered in the conversation, no extra DM
    with FilmDB(db_path) as db:
        assert db.pending() == []


async def test_sync_command_without_username(filmbot):
    msg = Message("!sync")
    await filmbot.on_message(msg)
    assert "LETTERBOXD_USERNAME" in msg.channel.sent[-1][0]


async def test_sync_failure_is_reported_not_raised(scheduled_bot):
    def broken(username):
        raise OSError("network down")

    scheduled_bot.fetch_feed = broken
    msg = Message("!sync")
    await scheduled_bot.on_message(msg)
    assert "Couldn't read your Letterboxd diary feed: network down" in msg.channel.sent[-1][0]


async def test_weekly_export_dms_csv_then_marks_exported(scheduled_bot, db_path):
    scheduled_bot.fetch_feed = lambda username: []
    with FilmDB(db_path) as db:
        db.enqueue(603, "The Matrix", 1999, watched_date="2026-12-12")
    await scheduled_bot.send_weekly_export()
    (text, (name, content)), = scheduled_bot.dms
    assert text.startswith("**Weekly export**") and "letterboxd.com/import" in text
    assert b"The Matrix,1999,603,2026-12-12" in content
    with FilmDB(db_path) as db:
        assert db.pending() == []


async def test_weekly_export_skips_films_already_on_letterboxd(scheduled_bot, db_path):
    with FilmDB(db_path) as db:
        db.enqueue(949, "Heat", 1995)
    await scheduled_bot.send_weekly_export()
    assert [t for t, _ in scheduled_bot.dms] == ["Already in your Letterboxd diary, so I took Heat out of the queue."]


async def test_weekly_export_keeps_queue_if_sending_fails(scheduled_bot, db_path):
    scheduled_bot.fetch_feed = lambda username: []

    async def offline(text, file=None):
        raise OSError("Discord unreachable")

    scheduled_bot.dm_owner = offline
    with FilmDB(db_path) as db:
        db.enqueue(603, "The Matrix", 1999)
    await scheduled_bot.send_weekly_export()
    with FilmDB(db_path) as db:
        assert len(db.pending()) == 1  # still pending, so next week's export includes it

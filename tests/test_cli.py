import datetime as dt
import os

import pytest

from filmlog import agent as agent_mod
from filmlog import cli
from filmlog.db import FilmDB
from filmlog.env import load_env


def test_load_env_parses_example_style_lines(tmp_path, monkeypatch):
    for key in ("TMDB_READ_TOKEN", "QUOTED", "EXPORTED", "ALREADY_SET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALREADY_SET", "from-shell")
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "TMDB_READ_TOKEN=eyJabc        # or TMDB_API_KEY=...\n"
        'QUOTED="has # hash"\n'
        "export EXPORTED=yes\n"
        "ALREADY_SET=from-file\n"
    )
    assert load_env([env]) == [env]
    assert os.environ["TMDB_READ_TOKEN"] == "eyJabc"
    assert os.environ["QUOTED"] == "has # hash"
    assert os.environ["EXPORTED"] == "yes"
    assert os.environ["ALREADY_SET"] == "from-shell"


def test_default_export_names_do_not_collide(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_env", lambda: [])
    db_path = tmp_path / "test.db"

    for tmdb_id in (1, 2):
        FilmDB(db_path).enqueue(tmdb_id, f"Film {tmdb_id}", 2020)
        cli.main(["--db", str(db_path), "export"])

    files = {p.name for p in tmp_path.glob("letterboxd_queue_*.csv")}
    assert len(files) == 2
    assert any(name.endswith("-2.csv") for name in files)


def test_export_to_existing_path_exits_without_marking(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_env", lambda: [])
    db_path, out = tmp_path / "test.db", tmp_path / "taken.csv"
    out.write_text("keep me")
    FilmDB(db_path).enqueue(1, "Film", 2020)
    with pytest.raises(SystemExit):
        cli.main(["--db", str(db_path), "export", "-o", str(out)])
    assert out.read_text() == "keep me"
    assert len(FilmDB(db_path).pending()) == 1


# ---------- watched dates ----------


@pytest.fixture
def fake_agent(monkeypatch):
    """Capture the FilmAgent the CLI builds, without calling Gemini."""
    made = {}

    class FakeAgent:
        def __init__(self, db, verbose=False, watched_date=None):
            made["watched_date"] = watched_date

        def handle(self, text):
            return "ok"

    monkeypatch.setattr(cli, "load_env", lambda: [])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(agent_mod, "FilmAgent", FakeAgent)
    return made


@pytest.mark.parametrize("argv", [
    ["add", "--date", "2024-03-09", "Heat"],
    ["add", "-d", "2024-03-09", "Heat"],
    ["--date", "2024-03-09", "add", "Heat"],
])
def test_add_date_in_either_position(tmp_path, fake_agent, argv):
    cli.main(["--db", str(tmp_path / "test.db"), *argv])
    assert fake_agent["watched_date"] == dt.date(2024, 3, 9)


def test_add_without_date_leaves_it_to_today(tmp_path, fake_agent):
    cli.main(["--db", str(tmp_path / "test.db"), "add", "Heat"])
    assert fake_agent["watched_date"] is None


@pytest.mark.parametrize("bad", ["last-night", "2999-01-01"])
def test_add_rejects_bad_date(tmp_path, fake_agent, bad):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "test.db"), "add", "--date", bad, "Heat"])
    assert "watched_date" not in fake_agent


def test_set_date_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_env", lambda: [])
    db_path = tmp_path / "test.db"
    FilmDB(db_path).enqueue(949, "Heat", 1995)
    cli.main(["--db", str(db_path), "set-date", "949", "2024-03-09"])
    assert "Heat: diary date set to 2024-03-09" in capsys.readouterr().out
    assert FilmDB(db_path).pending()[0]["watched_date"] == "2024-03-09"

    cli.main(["--db", str(db_path), "set-date", "12345", "2024-03-09"])
    assert "Not in the pending queue" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="before Heat came out"):
        cli.main(["--db", str(db_path), "set-date", "949", "1980-01-01"])


# ---------- migrate ----------

def test_migrate_copies_local_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_env", lambda: [])
    source, target = tmp_path / "local.db", tmp_path / "shared.db"
    with FilmDB(source) as db:
        db._ingest_rows([{"Name": "Heat", "Year": "1995"}], "test")
        db.enqueue(438631, "Dune", 2021)
    cli.main(["--db", str(target), "migrate", str(source)])
    assert "1 films added to history, 1 to the queue" in capsys.readouterr().out
    with FilmDB(target) as db:
        assert db.count_logged() == 1 and len(db.pending()) == 1


def test_migrate_refuses_to_copy_onto_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_env", lambda: [])
    path = tmp_path / "same.db"
    FilmDB(path).close()
    with pytest.raises(SystemExit, match="same file"):
        cli.main(["--db", str(path), "migrate", str(path)])


def test_unreachable_database_gives_a_clear_message(monkeypatch):
    pytest.importorskip("psycopg")
    monkeypatch.setattr(cli, "load_env", lambda: [])
    with pytest.raises(SystemExit, match="Couldn't connect to the database") as exc:
        cli.main(["--db", "postgresql://user:s3cret/pw@nonexistent.invalid:5432/postgres", "queue"])
    assert "s3cret" not in str(exc.value)  # never echo the password



# ---------- bot-env ----------

class FakeStdout:
    def __init__(self, tty=False):
        self.tty, self.lines = tty, []

    def isatty(self):
        return self.tty

    def write(self, text):
        self.lines.append(text)

    def flush(self):
        pass


@pytest.fixture
def bot_settings(monkeypatch):
    for key in cli.BOT_SECRETS + cli.OPTIONAL_BOT_SECRETS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DISCORD_TOKEN", "tok.en.value")
    monkeypatch.setenv("DISCORD_OWNER_ID", "123")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("TMDB_API_KEY", "t")
    monkeypatch.setenv("FILMLOG_DATABASE_URL", "postgresql://postgres.ref:ab&c/d}e@host:5432/postgres")


def test_bot_env_prints_values_exactly(bot_settings):
    out = FakeStdout()
    cli.bot_env(out)
    text = "".join(out.lines)
    assert "FILMLOG_DATABASE_URL=postgresql://postgres.ref:ab&c/d}e@host:5432/postgres\n" in text
    assert "DISCORD_TOKEN=tok.en.value\n" in text
    assert "DISCORD_CHANNEL_ID" not in text  # optional and unset


def test_bot_env_refuses_to_print_to_the_screen(bot_settings):
    with pytest.raises(SystemExit, match="pipe it"):
        cli.bot_env(FakeStdout(tty=True))


def test_bot_env_lists_what_is_missing(bot_settings, monkeypatch):
    monkeypatch.delenv("DISCORD_TOKEN")
    monkeypatch.delenv("TMDB_API_KEY")
    with pytest.raises(SystemExit, match="DISCORD_TOKEN, TMDB_API_KEY"):
        cli.bot_env(FakeStdout())


def test_sync_command(tmp_path, monkeypatch, capsys):
    from filmlog import letterboxd

    db_path = tmp_path / "test.db"
    with FilmDB(db_path) as db:
        db.enqueue(949, "Heat", 1995)
    seen = []

    def fake_fetch(username):
        seen.append(username)
        return [{"title": "Heat", "year": 1995, "tmdb_id": 949, "watched_date": "2026-12-12"}]

    monkeypatch.setattr(letterboxd, "fetch_feed", fake_fetch)
    monkeypatch.setenv("LETTERBOXD_USERNAME", "someone")
    cli.main(["--db", str(db_path), "sync"])
    out = capsys.readouterr().out
    assert seen == ["someone"]
    assert "1 new to your history" in out and "taken out of the queue: Heat" in out

    monkeypatch.delenv("LETTERBOXD_USERNAME")
    with pytest.raises(SystemExit, match="LETTERBOXD_USERNAME"):
        cli.main(["--db", str(db_path), "sync"])

"""filmlog CLI.

  filmlog seed letterboxd-export.zip      load what's already on your account
  filmlog add "watched Dune 2 and Heat"   let the agent match, check and queue (dated today)
  filmlog add -d yesterday "Heat"         ... with a different diary date (YYYY-MM-DD, today, yesterday)
  filmlog                                 interactive mode, one message per line
  filmlog queue                           show what's waiting to upload
  filmlog remove 550                      drop a queued film by TMDB id
  filmlog set-date 550 2026-12-10         change a queued film's diary date
  filmlog export                          write the import CSV and mark those rows as exported
  filmlog sync                            read your Letterboxd diary feed ($LETTERBOXD_USERNAME) into the history
  filmlog migrate                         copy ~/.filmlog/filmlog.db into $FILMLOG_DATABASE_URL (Supabase)
  filmlog bot                             run the Discord bot
  filmlog bot-env | ssh <server> sudo ...     copy the bot's settings from .env to its server (see README)
"""
import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from .db import FilmDB, default_db_path, parse_date, today
from .env import load_env


def _default_export_path() -> Path:
    """letterboxd_queue_YYYY-MM-DD.csv, or -2, -3... if an earlier export today already used that name."""
    base = f"letterboxd_queue_{today().isoformat()}"
    path, n = Path(f"{base}.csv"), 2
    while path.exists():
        path, n = Path(f"{base}-{n}.csv"), n + 1
    return path


BOT_SECRETS = ("DISCORD_TOKEN", "DISCORD_OWNER_ID", "GEMINI_API_KEY", "FILMLOG_DATABASE_URL")
OPTIONAL_BOT_SECRETS = (
    "DISCORD_CHANNEL_ID",
    "TMDB_API_KEY",
    "TMDB_READ_TOKEN",
    "GOOGLE_API_KEY",
    "FILMLOG_MODEL",
    "LETTERBOXD_USERNAME",
    "FILMLOG_EXPORT_DAY",
    "FILMLOG_EXPORT_TIME",
)


def bot_env(stdout=None) -> None:
    """Print the bot's settings as .env lines (NAME=VALUE), to pipe to the bot's server.

    Piping avoids shell quoting entirely, so values with & / } and the like (common in Supabase
    passwords) arrive intact and never end up in shell history.
    """
    stdout = stdout or sys.stdout
    if stdout.isatty():
        raise SystemExit("This prints secrets, so pipe it to the server instead (see README, 'Discord bot').")
    missing = [k for k in BOT_SECRETS if not os.environ.get(k)]
    if not (os.environ.get("TMDB_API_KEY") or os.environ.get("TMDB_READ_TOKEN")):
        missing.append("TMDB_API_KEY")
    if missing:
        raise SystemExit(f"Missing from .env (or your shell): {', '.join(missing)}")
    for key in BOT_SECRETS + OPTIONAL_BOT_SECRETS:
        value = os.environ.get(key)
        if value:
            if "\n" in value:
                raise SystemExit(f"{key} contains a line break; fix it in .env first.")
            print(f"{key}={value}", file=stdout)


def _date_arg(value: str) -> dt.date:
    try:
        return parse_date(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


DATE_HELP = "diary date: YYYY-MM-DD, 'today' or 'yesterday' (default today)"


def main(argv=None):
    load_env()
    p = argparse.ArgumentParser(prog="filmlog", description="Queue films you've watched for Letterboxd import.")
    p.add_argument("--db", help="SQLite path or postgres:// URL (default $FILMLOG_DATABASE_URL, else ~/.filmlog/filmlog.db)")
    p.add_argument("-v", "--verbose", action="store_true", help="print each tool call")
    p.add_argument("-d", "--date", type=_date_arg, help=DATE_HELP + "; for interactive mode")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("seed", help="load a Letterboxd export ZIP or CSV")
    s.add_argument("path", nargs="+")

    a = sub.add_parser("add", help="tell the agent what you watched")
    a.add_argument("text", nargs="+")
    # SUPPRESS: when not given here, keep a --date given before the subcommand.
    a.add_argument("-d", "--date", type=_date_arg, default=argparse.SUPPRESS, help=DATE_HELP)

    sub.add_parser("queue", help="list films waiting to upload")

    r = sub.add_parser("remove", help="remove a queued film")
    r.add_argument("tmdb_id", type=int)

    sd = sub.add_parser("set-date", help="change the diary date of a queued film")
    sd.add_argument("tmdb_id", type=int)
    sd.add_argument("date", type=_date_arg, help="YYYY-MM-DD, 'today' or 'yesterday'")

    e = sub.add_parser("export", help="write the Letterboxd import CSV")
    e.add_argument("-o", "--out", help="output path, must not exist yet (default letterboxd_queue_YYYY-MM-DD.csv, numbered if taken)")

    sy = sub.add_parser("sync", help="read your public Letterboxd diary feed into the history")
    sy.add_argument("username", nargs="?", help="Letterboxd username (default $LETTERBOXD_USERNAME)")

    m = sub.add_parser("migrate", help="copy a local SQLite database into this one (e.g. Supabase)")
    m.add_argument("source", nargs="?", help="SQLite file to copy from (default ~/.filmlog/filmlog.db or $FILMLOG_DB)")

    sub.add_parser("bot", help="run the Discord bot (needs DISCORD_TOKEN and DISCORD_OWNER_ID)")
    sub.add_parser("bot-env", help="print the bot's settings from .env, to pipe to its server")

    args = p.parse_args(argv)

    if args.cmd == "bot-env":
        bot_env()
        return

    if args.cmd == "bot":
        from .bot import main as run_bot  # imported late: discord.py is an optional dependency
        run_bot()
        return

    try:
        db = FilmDB(args.db)
    except Exception as e:
        if type(e).__module__.startswith("psycopg"):  # unreachable Postgres/Supabase: no traceback
            raise SystemExit(f"Couldn't connect to the database: {str(e).strip()}") from None
        raise

    if args.cmd == "migrate":
        source = Path(args.source).expanduser() if args.source else default_db_path()
        if db.kind == "sqlite" and Path(db.location).resolve() == source.resolve():
            raise SystemExit(
                "Source and destination are the same file. Set FILMLOG_DATABASE_URL (or --db postgres://...) "
                "to the database you're copying into."
            )
        if not source.is_file():
            raise SystemExit(f"{source} doesn't exist.")
        with FilmDB(source) as src:
            films, queued = db.copy_from(src)
        print(f"Copied {source} into {db.location}: {films} films added to history, {queued} to the queue.")
        print(f"History now holds {db.count_logged()} films.")
        return

    if args.cmd == "sync":
        from .letterboxd import fetch_feed

        username = args.username or os.environ.get("LETTERBOXD_USERNAME")
        if not username:
            raise SystemExit("Give a Letterboxd username, or set LETTERBOXD_USERNAME.")
        try:
            entries = fetch_feed(username)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        except OSError as e:
            raise SystemExit(f"Couldn't read the diary feed: {e}") from None
        added, cleared = db.sync_watched(entries)
        print(f"Read {len(entries)} diary entries: {added} new to your history.")
        if cleared:
            print("Already on Letterboxd, taken out of the queue: " + ", ".join(cleared))
        return

    if args.cmd == "seed":
        for path in args.path:
            print(f"{path}: {db.seed(path)} new films loaded")
        print(f"History now holds {db.count_logged()} films ({db.location})")
        return

    if args.cmd == "queue":
        rows = db.pending()
        if not rows:
            print("Queue is empty.")
        for row in rows:
            print(f"{row['watched_date']}  {row['title']} ({row['year']})  tmdb:{row['tmdb_id']}")
        return

    if args.cmd == "remove":
        print("Removed." if db.remove(args.tmdb_id) else "Not in the pending queue.")
        return

    if args.cmd == "set-date":
        try:
            title = db.set_date(args.tmdb_id, args.date)
        except ValueError as e:
            raise SystemExit(f"Not changed: {e}.")
        print(f"{title}: diary date set to {args.date.isoformat()}." if title else "Not in the pending queue.")
        return

    if args.cmd == "export":
        out = Path(args.out).expanduser() if args.out else _default_export_path()
        try:
            n = db.export(out)
        except FileExistsError:
            raise SystemExit(f"{out} already exists; not overwriting it. Pick another path with -o.")
        print(f"Wrote {n} films to {out}" if n else "Nothing pending, no file written.")
        if n:
            print("Upload it at letterboxd.com/import and check the matches before confirming.")
        return

    # add, or interactive mode
    if db.count_logged() == 0:
        print("Warning: cache is empty, so nothing will be detected as already logged. Run `filmlog seed <export.zip>` first.\n")

    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        raise SystemExit("Set GEMINI_API_KEY (free at aistudio.google.com/apikey), in your shell or in .env.")

    from google.genai import errors as genai_errors

    from .agent import FilmAgent  # imported late so seed/export work without API keys
    agent = FilmAgent(db, verbose=args.verbose, watched_date=args.date)

    def run(text: str) -> str:
        try:
            return agent.handle(text)
        except genai_errors.APIError as e:
            return f"Gemini API error ({e.code}): {e.message}"

    if args.cmd == "add":
        print(run(" ".join(args.text)))
        return

    dated = f" (diary date {args.date.isoformat()})" if args.date else ""
    print(f"What did you watch?{dated} (blank line or Ctrl-D to quit)")
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        if not line:
            break
        print(run(line), "\n")


if __name__ == "__main__":
    main()

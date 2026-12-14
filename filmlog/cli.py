"""filmlog CLI.

  filmlog seed letterboxd-export.zip      load what's already on your account
  filmlog add "watched Dune 2 and Heat"   let the agent match, check and queue (dated today)
  filmlog add -d yesterday "Heat"         ... with a different diary date (YYYY-MM-DD, today, yesterday)
  filmlog                                 interactive mode, one message per line
  filmlog queue                           show what's waiting to upload
  filmlog remove 550                      drop a queued film by TMDB id
  filmlog set-date 550 2026-12-10         change a queued film's diary date
  filmlog export                          write the import CSV and mark those rows as exported
"""
import argparse
import datetime as dt
import os
from pathlib import Path

from .db import FilmDB, parse_date
from .env import load_env


def _default_export_path() -> Path:
    """letterboxd_queue_YYYY-MM-DD.csv, or -2, -3... if an earlier export today already used that name."""
    base = f"letterboxd_queue_{dt.date.today().isoformat()}"
    path, n = Path(f"{base}.csv"), 2
    while path.exists():
        path, n = Path(f"{base}-{n}.csv"), n + 1
    return path


def _date_arg(value: str) -> dt.date:
    try:
        return parse_date(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


DATE_HELP = "diary date: YYYY-MM-DD, 'today' or 'yesterday' (default today)"


def main(argv=None):
    load_env()
    p = argparse.ArgumentParser(prog="filmlog", description="Queue films you've watched for Letterboxd import.")
    p.add_argument("--db", help="SQLite path (default ~/.filmlog/filmlog.db or $FILMLOG_DB)")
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

    args = p.parse_args(argv)
    db = FilmDB(args.db)

    if args.cmd == "seed":
        for path in args.path:
            print(f"{path}: {db.seed(path)} new films loaded")
        total = db.conn.execute("SELECT COUNT(*) FROM logged").fetchone()[0]
        print(f"Cache now holds {total} films")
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
    if db.conn.execute("SELECT COUNT(*) FROM logged").fetchone()[0] == 0:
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

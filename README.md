# filmlog

[![CI](https://github.com/AkhilKas/filmlog/actions/workflows/ci.yml/badge.svg)](https://github.com/AkhilKas/filmlog/actions/workflows/ci.yml)

Tell it what you watched in plain English. It finds the exact film on TMDB, checks whether it's already on your Letterboxd, and if not, queues it as a diary entry dated today, or on a date you choose. Once a week (or whenever), export the queue as a CSV and upload it to the Letterboxd importer.

Rewatches are always skipped. That's enforced in code (`FilmDB.enqueue`), not just in the prompt, so the model can't queue a film that's already logged even if it tries. Likewise, the agent can only check or queue a TMDB id that its own `search_tmdb` call returned, and the title and year written to the queue come from TMDB, not from the model.

## Setup

Needs Python 3.11 or newer.

```bash
pip install -e .
export GEMINI_API_KEY=...          # free: aistudio.google.com/apikey
export TMDB_API_KEY=...            # free: themoviedb.org/settings/api
```

Or copy `.env.example` to `.env` (in the folder you run `filmlog` from, or `~/.filmlog/.env`) and fill it in. Variables already set in your shell take precedence.

Seed the cache from your account export (Letterboxd Settings, Import & Export, Export Your Data):

```bash
filmlog seed ~/Downloads/letterboxd-yourname-2026-12-12.zip
```

It reads `watched.csv` and `diary.csv` from the ZIP. Re-seed from a fresh export any time; it only adds what's new.

## Use

```bash
filmlog add "watched Heat and the new Dune"
filmlog add --date yesterday "Heat"          # or -d 2026-12-10
filmlog                      # interactive, one message per line
filmlog -d yesterday         # interactive, everything dated yesterday
filmlog -v add "Oldboy"      # show every tool call
filmlog queue                # what's waiting to upload
filmlog remove 949           # drop one by TMDB id
filmlog set-date 949 2026-12-10   # change a queued film's diary date
filmlog export               # writes letterboxd_queue_YYYY-MM-DD.csv (-2, -3... if taken)
```

`export` never overwrites an existing file, so an earlier export you haven't uploaded yet is safe.

If a title is ambiguous (Oldboy 2003 vs 2013), the agent asks you before queuing.

Upload the exported file at letterboxd.com/import and check the matches on the preview screen. Because the CSV includes `tmdbID`, matching should be exact.

## How it works

```
your message
   -> Gemini (function-calling loop, agent.py)
        search_tmdb   -> pick the film, ask_user if unclear
        check_logged  -> SQLite: your seeded history + the queue
        queue_film    -> adds row with the diary date, refuses duplicates
   -> filmlog export  -> Title, Year, tmdbID, WatchedDate CSV
```

Exported rows stay in the database marked as exported, so a film you've uploaded is still recognized as logged without needing to re-seed.

## Known gaps

- **Films you log by hand** on the Letterboxd app or site aren't in the cache until you re-seed from a new export. If you log a film by hand and then also tell the agent, it will queue it again. The importer preview will show the duplicate, but re-seeding every month or so avoids it.
- **Matching against your history is by normalized title and year** (allowing a one-year difference), because Letterboxd's export doesn't include TMDB IDs. Two different films with the same title released a year apart could collide. This is rare. Titles in non-Latin scripts are matched exactly (case- and punctuation-insensitive) rather than transliterated.
- **The diary date comes from you, never from the AI.** It's today unless you pass `--date` (YYYY-MM-DD, `today` or `yesterday`). If you write "last night" without `--date`, the film is still dated today, and the reply tells you the `set-date` command to fix it. Dates in the future, or more than a year before the film's release, are refused as likely typos.
- **Exporting marks rows as done.** If you lose the CSV before uploading, there's no "re-export" command yet. The rows are still in the `queue` table in the SQLite file.

## Development

```bash
pip install -e '.[dev]'
pytest
```

## Config

| Variable | Default |
|---|---|
| `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | required |
| `FILMLOG_MODEL` | `gemini-3.5-flash-lite` |
| `FILMLOG_DB` | `~/.filmlog/filmlog.db` |
| `TMDB_API_KEY` or `TMDB_READ_TOKEN` | required (either one; you don't need both) |

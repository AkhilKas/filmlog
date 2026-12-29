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
filmlog sync yourname       # read your Letterboxd diary feed (default $LETTERBOXD_USERNAME)
```

`export` never overwrites an existing file, so an earlier export you haven't uploaded yet is safe.

If a title is ambiguous (Oldboy 2003 vs 2013), the agent asks you before queuing.

Upload the exported file at letterboxd.com/import and check the matches on the preview screen. Because the CSV includes `tmdbID`, matching should be exact.

## Discord bot

Message a Discord bot instead of using the terminal: `watched Heat yesterday and Dune on Saturday`. It runs on a free [Oracle Cloud](https://www.oracle.com/cloud/free/) server, and keeps your history and queue in [Supabase](https://supabase.com), the same database the `filmlog` command uses, so both always agree.

```
you: watched Heat yesterday and Parasite on Saturday
bot: Heat (1995): queued
     Parasite (2019): queued

     Added to your queue
     • Heat (1995): Sun 13 Dec 2026
     • Parasite (2019): Sat 12 Dec 2026
     [Change date: Heat] [Change date: Parasite]
```

- It only answers you (`DISCORD_OWNER_ID`), in DMs or in one channel (`DISCORD_CHANNEL_ID`).
- Say when you watched ("yesterday", "last night", "on Saturday", "Dec 3"); no day means today. The AI reads the day, filmlog checks it (not in the future, not long before release), and the "Added to your queue" list shows each date as stored, with a **Change date** button.
- Commands: `!queue`, `!date <tmdb_id> <date>`, `!remove <tmdb_id>`, `!export` (sends the CSV), `!sync` (check your Letterboxd diary now), `!seed` with your Letterboxd ZIP attached, `!help`.

### Staying in sync with Letterboxd

Letterboxd doesn't offer an API for personal projects, so filmlog can't post to your diary. Uploading the CSV at [letterboxd.com/import](https://letterboxd.com/import/) stays a manual step, and two optional settings make it a short one:

- **`LETTERBOXD_USERNAME`**: every 6 hours the bot reads your public diary feed (`letterboxd.com/<username>/rss/`, your latest entries). Films you logged directly on Letterboxd join your history, so they're never queued again. If one was waiting in the queue, the bot takes it out and tells you, so it isn't uploaded twice. `filmlog sync` does the same from the terminal.
- **`FILMLOG_EXPORT_DAY`** (e.g. `sun`) and **`FILMLOG_EXPORT_TIME`** (default `18:00`, in `FILMLOG_TZ`): once a week the bot syncs the feed, then DMs you the import CSV with the upload link, and marks those films exported once the message is delivered. Nothing is sent when the queue is empty.

### 1. Supabase (the shared database)

1. Create a free project at [supabase.com](https://supabase.com) and note the database password.
2. Click **Connect** and copy the **Session pooler** connection string. It looks like `postgresql://postgres.<project>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres`. The session pooler works from any network; the "direct connection" needs IPv6.
3. Add it to your `.env` as `FILMLOG_DATABASE_URL=...`, then copy your existing history and queue across:

   ```bash
   pip install -e '.[postgres]'
   filmlog migrate          # copies ~/.filmlog/filmlog.db into Supabase; safe to repeat
   ```

   From now on the `filmlog` command uses Supabase too. Tables live in their own `filmlog` schema, which Supabase's public Data API doesn't expose.

Free Supabase projects pause after a week without database activity. The bot writes a tiny "heartbeat" every 12 hours to prevent that. If the bot is off for a week and the project pauses, restore it from the Supabase dashboard; nothing is lost.

### 2. Discord

1. At the [Discord Developer Portal](https://discord.com/developers/applications), create an application, open **Bot**, and **Reset Token**. That's `DISCORD_TOKEN`.
2. Only if you want to use a server channel rather than DMs: on the same page, turn on **Message Content Intent**.
3. Under **OAuth2 → URL Generator**, tick the `bot` scope and the permissions *View Channels*, *Send Messages*, *Attach Files* and *Read Message History*. Open the generated link and add the bot to a private server of yours (you need a server in common to DM it).
4. In Discord, turn on **Settings → Advanced → Developer Mode**, then right-click your name → **Copy User ID**: that's `DISCORD_OWNER_ID`. For a channel, right-click it → **Copy Channel ID** for `DISCORD_CHANNEL_ID`.
5. Try it on your computer first: `pip install -e '.[postgres,discord]'`, add the values to `.env`, and run `filmlog bot`.

### 3. Oracle Cloud (keeps it running)

The bot runs as a background service on an Oracle Cloud Always Free server: it starts when the server boots, restarts if it stops, and runs as a locked-down user that can only make outgoing connections. It uses about 100 MB of memory, so the smallest server is plenty.

1. In the Oracle Cloud console, **create a compute instance**: image **Canonical Ubuntu 24.04**, shape **VM.Standard.E2.1.Micro** (Always Free, AMD) or **VM.Standard.A1.Flex** (Always Free, Arm). Add your SSH public key, and note the instance's public IP. No inbound ports are needed besides SSH, which is open by default.
2. **Install the bot** (replace `IP`; the user is `ubuntu` on Ubuntu, `opc` on Oracle Linux):

   ```bash
   ssh ubuntu@IP 'curl -fsSL https://raw.githubusercontent.com/AkhilKas/filmlog/main/deploy/oracle/setup.sh | sudo bash'
   ```

3. **Send it the settings from your `.env`**, then check it logged in:

   ```bash
   filmlog bot-env | ssh ubuntu@IP sudo /opt/filmlog/deploy/oracle/setup.sh set-env
   ssh ubuntu@IP journalctl -u filmlog-bot -f    # should show "Logged in as ..."
   ```

   `filmlog bot-env` prints `DISCORD_TOKEN`, `DISCORD_OWNER_ID`, `GEMINI_API_KEY`, `TMDB_API_KEY`, `FILMLOG_DATABASE_URL` and, if set, `DISCORD_CHANNEL_ID`, `LETTERBOXD_USERNAME`, `FILMLOG_EXPORT_DAY` and `FILMLOG_EXPORT_TIME`. Piping avoids shell quoting, which matters because Supabase passwords often contain characters like `&`, `/` or `}` that break a typed command, and it keeps the values out of your shell history. On the server they're saved to `/etc/filmlog/.env`, readable only by root and the bot. Run the same pipe again after changing a setting.

Stop `filmlog bot` on your computer once the server runs it, or both copies will answer. The service sets `FILMLOG_TZ` (what "today" means) to `America/New_York` in `deploy/oracle/filmlog-bot.service`.

**Idle servers:** Oracle may reclaim Always Free instances that look idle for a week (95th-percentile CPU, network and, on Arm, memory use below 20%), and a bot waiting for messages looks idle. Upgrading the account to Pay As You Go is widely reported to stop this, with Always Free resources still free. If the server is ever reclaimed, nothing is lost: your data is in Supabase, so create a new instance and repeat steps 2 and 3.

**Automatic deploys:** let GitHub update the bot after every merge to `main`, once all checks pass:

```bash
ssh-keygen -t ed25519 -N '' -C filmlog-deploy -f filmlog-deploy        # a key just for deploys
# Allow it on the server, restricted to running the update script and nothing else:
{ printf 'command="sudo /opt/filmlog/deploy/oracle/setup.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty '
  cat filmlog-deploy.pub; } | ssh ubuntu@IP 'cat >> ~/.ssh/authorized_keys'
ssh-keyscan -t ed25519 IP > known_hosts                                  # the server's identity, for pinning
ssh-keygen -lf known_hosts         # must match the fingerprint shown when you first connected
```

Then add four repository secrets, in the browser (GitHub → Settings → Secrets and variables → Actions) or with `gh`, and delete the local files:

```bash
gh secret set ORACLE_SSH_KEY < filmlog-deploy
gh secret set ORACLE_SSH_HOST --body IP
gh secret set ORACLE_SSH_USER --body ubuntu
gh secret set ORACLE_SSH_KNOWN_HOSTS < known_hosts
rm filmlog-deploy filmlog-deploy.pub known_hosts
```

Because of the `command=` restriction, the deploy key can't open a shell or run anything else on the server, even if it leaked: whatever is asked, the server runs the update script. GitHub also refuses to connect if the server's identity doesn't match the pinned one. Until `ORACLE_SSH_KEY` exists, the deploy step is skipped. To update by hand instead: `ssh ubuntu@IP sudo /opt/filmlog/deploy/oracle/setup.sh`.

## How it works

```
your message (terminal, or Discord via bot.py)
   -> Gemini (function-calling loop, agent.py)
        search_tmdb   -> pick the film, ask_user if unclear
        check_logged  -> database: your seeded history + the queue
        queue_film    -> adds row with the diary date, refuses duplicates
   -> filmlog export / !export  -> Title, Year, tmdbID, WatchedDate CSV

database = Supabase (Postgres) when FILMLOG_DATABASE_URL is set, else a local SQLite file
```

Exported rows stay in the database marked as exported, so a film you've uploaded is still recognized as logged without needing to re-seed.

## Known gaps

- **Films you log by hand** on the Letterboxd app or site are only picked up from your diary feed (set `LETTERBOXD_USERNAME`, or run `filmlog sync`), which covers your latest entries but not films marked watched without a diary entry. For those, re-seed from a new export now and then.
- **Matching against your history is by normalized title and year** (allowing a one-year difference), because Letterboxd's export doesn't include TMDB IDs. Two different films with the same title released a year apart could collide. This is rare. Titles in non-Latin scripts are matched exactly (case- and punctuation-insensitive) rather than transliterated.
- **In the terminal, the diary date comes from you, never from the AI.** It's today unless you pass `--date` (YYYY-MM-DD, `today` or `yesterday`). If you write "last night" without `--date`, the film is still dated today, and the reply tells you the `set-date` command to fix it. Dates in the future, or more than a year before the film's release, are refused as likely typos.
- **Exporting marks rows as done.** If you lose the CSV before uploading, there's no "re-export" command yet. The rows are still in the `queue` table of the database.

## Development

```bash
pip install -e '.[dev]'
pytest
```

Database tests also run against Postgres when `FILMLOG_TEST_DATABASE_URL` points at a disposable database (each test uses its own throwaway schema); CI does this with a Postgres container.

## Config

| Variable | Default |
|---|---|
| `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | required |
| `FILMLOG_MODEL` | `gemini-3.5-flash-lite` |
| `FILMLOG_DATABASE_URL` | unset: use the local SQLite file. Set to a Supabase/Postgres URL to share one database with the bot |
| `FILMLOG_DB` | `~/.filmlog/filmlog.db` (local SQLite file) |
| `FILMLOG_TZ` | this computer's time zone; e.g. `America/New_York` (set in `deploy/oracle/filmlog-bot.service` for the bot) |
| `DISCORD_TOKEN`, `DISCORD_OWNER_ID` | required for `filmlog bot` |
| `DISCORD_CHANNEL_ID` | optional: a server channel the bot also answers in |
| `LETTERBOXD_USERNAME` | optional: read your public diary feed every 6 hours (and for `filmlog sync`) |
| `FILMLOG_EXPORT_DAY` | optional: weekday for the bot's weekly CSV DM, e.g. `sun`; unset or `off` for none |
| `FILMLOG_EXPORT_TIME` | `18:00` (in `FILMLOG_TZ`) |
| `TMDB_API_KEY` or `TMDB_READ_TOKEN` | required (either one; you don't need both) |

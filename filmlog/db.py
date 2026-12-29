"""What's already on Letterboxd, plus the queue of new diary entries.

Stored in a local SQLite file by default, or in Postgres (e.g. Supabase) when FILMLOG_DATABASE_URL is set,
so the CLI on your computer and the Discord bot in the cloud can share one database.
"""
import csv
import datetime as dt
import io
import os
import re
import sqlite3
import unicodedata
import zipfile
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

PG_SCHEMA = "filmlog"  # its own schema: Supabase's public Data API only exposes "public"
TABLES = ("logged", "queue", "heartbeat")

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS logged (
    id      INTEGER PRIMARY KEY,
    title   TEXT NOT NULL,
    year    INTEGER,
    norm    TEXT NOT NULL,
    source  TEXT,
    UNIQUE (norm, year)
);
CREATE INDEX IF NOT EXISTS logged_norm ON logged (norm);

CREATE TABLE IF NOT EXISTS queue (
    tmdb_id      INTEGER PRIMARY KEY,
    title        TEXT NOT NULL,
    year         INTEGER,
    norm         TEXT NOT NULL,
    watched_date TEXT NOT NULL,
    queued_at    TEXT NOT NULL,
    exported_at  TEXT
);

CREATE TABLE IF NOT EXISTS heartbeat (
    id      INTEGER PRIMARY KEY,
    beat_at TEXT NOT NULL
);
"""


def _pg_schema_sql(schema: str) -> list[str]:
    return [
        f"CREATE SCHEMA IF NOT EXISTS {schema}",
        f"""CREATE TABLE IF NOT EXISTS {schema}.logged (
            id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            title   TEXT NOT NULL,
            year    INTEGER,
            norm    TEXT NOT NULL,
            source  TEXT,
            UNIQUE (norm, year)
        )""",
        f"CREATE INDEX IF NOT EXISTS logged_norm ON {schema}.logged (norm)",
        f"""CREATE TABLE IF NOT EXISTS {schema}.queue (
            tmdb_id      BIGINT PRIMARY KEY,
            title        TEXT NOT NULL,
            year         INTEGER,
            norm         TEXT NOT NULL,
            watched_date TEXT NOT NULL,
            queued_at    TEXT NOT NULL,
            exported_at  TEXT
        )""",
        f"""CREATE TABLE IF NOT EXISTS {schema}.heartbeat (
            id      INTEGER PRIMARY KEY,
            beat_at TEXT NOT NULL
        )""",
    ]


def default_db_path() -> Path:
    """Read FILMLOG_DB at call time, so a .env loaded by the CLI is respected."""
    return Path(os.environ.get("FILMLOG_DB") or Path.home() / ".filmlog" / "filmlog.db").expanduser()


def is_postgres_url(target) -> bool:
    return str(target).startswith(("postgres://", "postgresql://"))


def encode_password(url: str) -> str:
    """Percent-encode special characters in a postgres:// URL's password.

    Supabase passwords often contain characters like / ? # & @. Pasted into a URL as-is, they break it:
    a '/' ends the login part early, so the username gets read as the host name. A password that is
    already percent-encoded (contains %XX) is left alone.
    """
    scheme, sep, rest = url.partition("://")
    if not sep or "@" not in rest:
        return url
    userinfo, _, hostpart = rest.rpartition("@")  # the host can't contain '@'; a password can
    user, colon, password = userinfo.partition(":")
    if not colon or re.search(r"%[0-9A-Fa-f]{2}", password):
        return url
    return f"{scheme}://{user}:{quote(password, safe='')}@{hostpart}"


def _now() -> dt.datetime:
    """Current time in FILMLOG_TZ (e.g. America/New_York), else this computer's time zone.

    Cloud servers usually run on UTC, where 'today' can already be tomorrow in the evening.
    """
    tz = os.environ.get("FILMLOG_TZ")
    return dt.datetime.now(ZoneInfo(tz)) if tz else dt.datetime.now()


def today() -> dt.date:
    return _now().date()


def _stamp() -> str:
    return _now().isoformat(timespec="seconds")


def normalize(title: str) -> str:
    """Loose title key so 'Love & Other Drugs' matches 'Love and Other Drugs'.

    Titles with no Latin letters or digits (e.g. '기생충', '八佰') would reduce to an empty
    string and collide with each other, so those fall back to a Unicode-aware key instead.
    """
    t = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    t = t.lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    t = re.sub(r"^(the|a|an) ", "", t)
    t = re.sub(r"\s+", " ", t)
    if t:
        return t
    t = unicodedata.normalize("NFKC", title).casefold()
    t = re.sub(r"[\W_]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_date(value) -> dt.date:
    """A watched date from 'today', 'yesterday', YYYY-MM-DD or a date. Never in the future."""
    if isinstance(value, dt.date):
        day = value
    else:
        text = str(value).strip().lower()
        if text == "today":
            day = today()
        elif text == "yesterday":
            day = today() - dt.timedelta(days=1)
        else:
            try:
                day = dt.date.fromisoformat(text)
            except ValueError:
                raise ValueError(f"'{value}' is not a date; use YYYY-MM-DD, 'today' or 'yesterday'") from None
    if day > today():
        raise ValueError(f"{day.isoformat()} is in the future")
    return day


def _check_release(day: dt.date, title: str, year) -> None:
    """Catch typos like 2016 for 2026: no watching a film more than a year before its release year."""
    year = _to_year(year)
    if year and day.year < year - 1:
        raise ValueError(f"{day.isoformat()} is before {title} came out ({year})")


def _to_year(value):
    try:
        return int(str(value).strip()[:4])
    except (TypeError, ValueError):
        return None


class FilmDB:
    """target: a SQLite path, or a postgres:// URL. Default: $FILMLOG_DATABASE_URL, else $FILMLOG_DB / ~/.filmlog."""

    def __init__(self, target: Path | str | None = None, *, pg_schema: str = PG_SCHEMA):
        if target is None:
            target = os.environ.get("FILMLOG_DATABASE_URL") or default_db_path()
        if is_postgres_url(target):
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", pg_schema):
                raise ValueError(f"bad schema name {pg_schema!r}")
            import psycopg  # optional dependency: pip install 'filmlog[postgres]'
            from psycopg.rows import dict_row

            self.kind = "postgres"
            # prepare_threshold=None: works through Supabase's transaction pooler (port 6543) as well.
            self.conn = psycopg.connect(
                encode_password(str(target)), row_factory=dict_row, prepare_threshold=None, connect_timeout=15
            )
            self.tables = {t: f"{pg_schema}.{t}" for t in TABLES}
            self.location = f"Postgres ({self.conn.info.host}, schema {pg_schema})"
            for stmt in _pg_schema_sql(pg_schema):
                self.conn.execute(stmt)
            self.conn.commit()
        else:
            path = Path(target).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.kind = "sqlite"
            self.conn = sqlite3.connect(path)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(SQLITE_SCHEMA)
            self.tables = {t: t for t in TABLES}
            self.location = str(path)
            self._repair_empty_norms()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------- SQL helpers: one query text for both databases ----------

    def _sql(self, sql: str) -> str:
        sql = sql.format(**self.tables)
        return sql.replace("?", "%s") if self.kind == "postgres" else sql

    def _exec(self, sql: str, params=()):
        return self.conn.execute(self._sql(sql), params)

    def _exec_many(self, sql: str, rows: list) -> None:
        if not rows:
            return
        if self.kind == "postgres":
            with self.conn.cursor() as cur:
                cur.executemany(self._sql(sql), rows)
        else:
            self.conn.executemany(self._sql(sql), rows)

    def _count(self, table: str) -> int:
        return self._exec(f"SELECT COUNT(*) AS n FROM {{{table}}}").fetchone()["n"]

    def count_logged(self) -> int:
        return self._count("logged")

    def _repair_empty_norms(self):
        """Older SQLite versions stored an empty key for non-Latin titles; recompute those."""
        for table, key in (("logged", "id"), ("queue", "tmdb_id")):
            rows = self.conn.execute(f"SELECT {key}, title FROM {table} WHERE norm = ''").fetchall()
            for row in rows:
                # OR IGNORE: if the fixed key now duplicates a row, keep the existing one.
                self.conn.execute(
                    f"UPDATE OR IGNORE {table} SET norm = ? WHERE {key} = ?", (normalize(row["title"]), row[key])
                )
        self.conn.commit()

    # ---------- seeding from Letterboxd exports ----------

    def _ingest_rows(self, rows, source: str) -> int:
        params = []
        for row in rows:
            title = (row.get("Name") or row.get("Title") or "").strip()
            if title and normalize(title):
                params.append((title, _to_year(row.get("Year")), normalize(title), source))
        before = self.count_logged()
        self._exec_many(
            "INSERT INTO {logged} (title, year, norm, source) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING", params
        )
        self.conn.commit()
        return self.count_logged() - before

    def seed(self, path: str) -> int:
        """Load a Letterboxd export ZIP, or any CSV with Name/Title and Year columns."""
        path = Path(path).expanduser()
        if path.suffix.lower() == ".zip":
            added = 0
            with zipfile.ZipFile(path) as zf:
                for name in zf.namelist():
                    base = name.rsplit("/", 1)[-1]
                    if base in ("watched.csv", "diary.csv"):
                        text = zf.read(name).decode("utf-8-sig")
                        added += self._ingest_rows(csv.DictReader(io.StringIO(text)), base)
            return added
        with open(path, newline="", encoding="utf-8-sig") as f:
            return self._ingest_rows(csv.DictReader(f), path.name)

    def sync_watched(self, entries: list[dict]) -> tuple[int, list[str]]:
        """Record films logged directly on Letterboxd (from the diary feed).

        Each goes into the history, so it's never queued as new. A pending queue entry for the same
        film is marked exported: it's already on Letterboxd, and uploading it would add a duplicate.
        Returns (films added to history, titles taken out of the queue).
        """
        added = self._ingest_rows(({"Name": e["title"], "Year": e["year"]} for e in entries), "rss")
        cleared, stamp = [], _stamp()
        for e in entries:
            row = self._exec(
                "SELECT title FROM {queue} WHERE tmdb_id = ? AND exported_at IS NULL", (e["tmdb_id"],)
            ).fetchone()
            if row:
                self._exec("UPDATE {queue} SET exported_at = ? WHERE tmdb_id = ?", (stamp, e["tmdb_id"]))
                cleared.append(row["title"])
        self.conn.commit()
        return added, cleared

    def copy_from(self, source: "FilmDB") -> tuple[int, int]:
        """Copy another database's history and queue into this one, skipping what's already here.

        Returns (films added to history, films added to the queue).
        """
        logged = [(r["title"], r["year"], r["norm"], r["source"])
                  for r in source._exec("SELECT title, year, norm, source FROM {logged}").fetchall()]
        queue = [(r["tmdb_id"], r["title"], r["year"], r["norm"], r["watched_date"], r["queued_at"], r["exported_at"])
                 for r in source._exec("SELECT * FROM {queue}").fetchall()]
        before = (self.count_logged(), self._count("queue"))
        self._exec_many(
            "INSERT INTO {logged} (title, year, norm, source) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING", logged
        )
        self._exec_many(
            "INSERT INTO {queue} (tmdb_id, title, year, norm, watched_date, queued_at, exported_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            queue,
        )
        self.conn.commit()
        return self.count_logged() - before[0], self._count("queue") - before[1]

    # ---------- checking ----------

    def check(self, tmdb_id: int, title: str, year, original_title: str | None = None) -> dict:
        q = self._exec("SELECT * FROM {queue} WHERE tmdb_id = ?", (tmdb_id,)).fetchone()
        if q:
            state = "exported" if q["exported_at"] else "pending upload"
            return {"status": "already_queued", "detail": f"{q['title']} ({q['year']}) is in your queue ({state}), diary date {q['watched_date']}"}

        year = _to_year(year)
        keys = {normalize(title)}
        if original_title:
            keys.add(normalize(original_title))
        keys.discard("")  # an empty key would match every other unkeyable title
        for key in keys:
            for row in self._exec("SELECT title, year FROM {logged} WHERE norm = ?", (key,)).fetchall():
                # Allow a one-year slip: festival vs. wide release years differ between sites.
                if year is None or row["year"] is None or abs(row["year"] - year) <= 1:
                    return {"status": "already_logged", "detail": f"Matches '{row['title']}' ({row['year']}) on your Letterboxd"}
        return {"status": "not_logged"}

    # ---------- queue ----------

    def enqueue(self, tmdb_id: int, title: str, year, original_title: str | None = None, watched_date=None) -> dict:
        """Queue a film as a diary entry on watched_date (default today). Raises ValueError for a bad date."""
        day = parse_date(watched_date) if watched_date else today()
        _check_release(day, title, year)
        existing = self.check(tmdb_id, title, year, original_title)
        if existing["status"] != "not_logged":
            # Hard guardrail: never queue a rewatch, whatever the model decided.
            return {"queued": False, **existing}
        self._exec(
            "INSERT INTO {queue} (tmdb_id, title, year, norm, watched_date, queued_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tmdb_id, title, _to_year(year), normalize(title), day.isoformat(), _stamp()),
        )
        self.conn.commit()
        return {
            "queued": True,
            "tmdb_id": tmdb_id,
            "title": title,
            "year": _to_year(year),
            "watched_date": day.isoformat(),
            "detail": f"Queued {title} ({year}) with diary date {day.isoformat()}",
        }

    def set_date(self, tmdb_id: int, watched_date) -> str | None:
        """Change the diary date of a pending film. Returns its title, or None if it isn't pending.

        Raises ValueError for a bad date.
        """
        day = parse_date(watched_date)
        row = self._exec(
            "SELECT title, year FROM {queue} WHERE tmdb_id = ? AND exported_at IS NULL", (tmdb_id,)
        ).fetchone()
        if row is None:
            return None
        _check_release(day, row["title"], row["year"])
        self._exec("UPDATE {queue} SET watched_date = ? WHERE tmdb_id = ?", (day.isoformat(), tmdb_id))
        self.conn.commit()
        return row["title"]

    def pending(self):
        return self._exec("SELECT * FROM {queue} WHERE exported_at IS NULL ORDER BY queued_at").fetchall()

    def remove(self, tmdb_id: int) -> bool:
        cur = self._exec("DELETE FROM {queue} WHERE tmdb_id = ? AND exported_at IS NULL", (tmdb_id,))
        self.conn.commit()
        return cur.rowcount > 0

    # ---------- export ----------

    def export_csv(self) -> tuple[str, list[int]]:
        """The Letterboxd import CSV for every pending film, and their ids. Marks nothing."""
        rows = self.pending()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Title", "Year", "tmdbID", "WatchedDate"])
        for r in rows:
            w.writerow([r["title"], r["year"] or "", r["tmdb_id"], r["watched_date"]])
        return buf.getvalue(), [r["tmdb_id"] for r in rows]

    def mark_exported(self, tmdb_ids: list[int]) -> None:
        stamp = _stamp()
        self._exec_many("UPDATE {queue} SET exported_at = ? WHERE tmdb_id = ?", [(stamp, i) for i in tmdb_ids])
        self.conn.commit()

    def export(self, out_path: str) -> int:
        """Write pending rows to a new CSV and mark them exported.

        Raises FileExistsError rather than overwriting: an earlier export may not be uploaded yet,
        and its rows are already marked exported, so overwriting it would lose them.
        """
        text, ids = self.export_csv()
        if not ids:
            return 0
        with open(out_path, "x", newline="", encoding="utf-8") as f:
            f.write(text)
        self.mark_exported(ids)
        return len(ids)

    # ---------- keep-alive ----------

    def heartbeat(self) -> None:
        """A tiny write. Supabase pauses free projects after a week without database activity."""
        self._exec(
            "INSERT INTO {heartbeat} (id, beat_at) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET beat_at = excluded.beat_at",
            (_stamp(),),
        )
        self.conn.commit()

"""Local cache of what's already on Letterboxd, plus the queue of new diary entries."""
import csv
import datetime as dt
import io
import os
import re
import sqlite3
import unicodedata
import zipfile
from pathlib import Path


def default_db_path() -> Path:
    """Read FILMLOG_DB at call time, so a .env loaded by the CLI is respected."""
    return Path(os.environ.get("FILMLOG_DB") or Path.home() / ".filmlog" / "filmlog.db").expanduser()


SCHEMA = """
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
"""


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
            day = dt.date.today()
        elif text == "yesterday":
            day = dt.date.today() - dt.timedelta(days=1)
        else:
            try:
                day = dt.date.fromisoformat(text)
            except ValueError:
                raise ValueError(f"'{value}' is not a date; use YYYY-MM-DD, 'today' or 'yesterday'") from None
    if day > dt.date.today():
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
    def __init__(self, path: Path | str | None = None):
        path = Path(path).expanduser() if path else default_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._repair_empty_norms()

    def _repair_empty_norms(self):
        """Older versions stored an empty key for non-Latin titles; recompute those."""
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
        added = 0
        for row in rows:
            title = (row.get("Name") or row.get("Title") or "").strip()
            if not title or not normalize(title):
                continue
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO logged (title, year, norm, source) VALUES (?, ?, ?, ?)",
                (title, _to_year(row.get("Year")), normalize(title), source),
            )
            added += cur.rowcount
        self.conn.commit()
        return added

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

    # ---------- checking ----------

    def check(self, tmdb_id: int, title: str, year, original_title: str | None = None) -> dict:
        q = self.conn.execute("SELECT * FROM queue WHERE tmdb_id = ?", (tmdb_id,)).fetchone()
        if q:
            state = "exported" if q["exported_at"] else "pending upload"
            return {"status": "already_queued", "detail": f"{q['title']} ({q['year']}) is in your queue ({state}), diary date {q['watched_date']}"}

        year = _to_year(year)
        keys = {normalize(title)}
        if original_title:
            keys.add(normalize(original_title))
        keys.discard("")  # an empty key would match every other unkeyable title
        for key in keys:
            for row in self.conn.execute("SELECT title, year FROM logged WHERE norm = ?", (key,)):
                # Allow a one-year slip: festival vs. wide release years differ between sites.
                if year is None or row["year"] is None or abs(row["year"] - year) <= 1:
                    return {"status": "already_logged", "detail": f"Matches '{row['title']}' ({row['year']}) on your Letterboxd"}
        return {"status": "not_logged"}

    # ---------- queue ----------

    def enqueue(self, tmdb_id: int, title: str, year, original_title: str | None = None, watched_date=None) -> dict:
        """Queue a film as a diary entry on watched_date (default today). Raises ValueError for a bad date."""
        day = parse_date(watched_date) if watched_date else dt.date.today()
        _check_release(day, title, year)
        existing = self.check(tmdb_id, title, year, original_title)
        if existing["status"] != "not_logged":
            # Hard guardrail: never queue a rewatch, whatever the model decided.
            return {"queued": False, **existing}
        self.conn.execute(
            "INSERT INTO queue (tmdb_id, title, year, norm, watched_date, queued_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tmdb_id, title, _to_year(year), normalize(title), day.isoformat(), dt.datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()
        return {"queued": True, "detail": f"Queued {title} ({year}) with diary date {day.isoformat()}"}

    def set_date(self, tmdb_id: int, watched_date) -> str | None:
        """Change the diary date of a pending film. Returns its title, or None if it isn't pending.

        Raises ValueError for a bad date.
        """
        day = parse_date(watched_date)
        row = self.conn.execute(
            "SELECT title, year FROM queue WHERE tmdb_id = ? AND exported_at IS NULL", (tmdb_id,)
        ).fetchone()
        if row is None:
            return None
        _check_release(day, row["title"], row["year"])
        self.conn.execute("UPDATE queue SET watched_date = ? WHERE tmdb_id = ?", (day.isoformat(), tmdb_id))
        self.conn.commit()
        return row["title"]

    def pending(self):
        return self.conn.execute(
            "SELECT * FROM queue WHERE exported_at IS NULL ORDER BY queued_at"
        ).fetchall()

    def remove(self, tmdb_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM queue WHERE tmdb_id = ? AND exported_at IS NULL", (tmdb_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def export(self, out_path: str) -> int:
        """Write pending rows to a new CSV and mark them exported.

        Raises FileExistsError rather than overwriting: an earlier export may not be uploaded yet,
        and its rows are already marked exported, so overwriting it would lose them.
        """
        rows = self.pending()
        if not rows:
            return 0
        with open(out_path, "x", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Title", "Year", "tmdbID", "WatchedDate"])
            for r in rows:
                w.writerow([r["title"], r["year"] or "", r["tmdb_id"], r["watched_date"]])
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        self.conn.executemany(
            "UPDATE queue SET exported_at = ? WHERE tmdb_id = ?", [(stamp, r["tmdb_id"]) for r in rows]
        )
        self.conn.commit()
        return len(rows)

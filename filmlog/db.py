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

DEFAULT_DB = Path(os.environ.get("FILMLOG_DB", Path.home() / ".filmlog" / "filmlog.db"))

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
    """Loose title key so 'Love & Other Drugs' matches 'Love and Other Drugs'."""
    t = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    t = t.lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    t = re.sub(r"^(the|a|an) ", "", t)
    return re.sub(r"\s+", " ", t)


def _to_year(value):
    try:
        return int(str(value).strip()[:4])
    except (TypeError, ValueError):
        return None


class FilmDB:
    def __init__(self, path: Path = DEFAULT_DB):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # ---------- seeding from Letterboxd exports ----------

    def _ingest_rows(self, rows, source: str) -> int:
        added = 0
        for row in rows:
            title = (row.get("Name") or row.get("Title") or "").strip()
            if not title:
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
        for key in keys:
            for row in self.conn.execute("SELECT title, year FROM logged WHERE norm = ?", (key,)):
                # Allow a one-year slip: festival vs. wide release years differ between sites.
                if year is None or row["year"] is None or abs(row["year"] - year) <= 1:
                    return {"status": "already_logged", "detail": f"Matches '{row['title']}' ({row['year']}) on your Letterboxd"}
        return {"status": "not_logged"}

    # ---------- queue ----------

    def enqueue(self, tmdb_id: int, title: str, year, original_title: str | None = None) -> dict:
        existing = self.check(tmdb_id, title, year, original_title)
        if existing["status"] != "not_logged":
            # Hard guardrail: never queue a rewatch, whatever the model decided.
            return {"queued": False, **existing}
        today = dt.date.today().isoformat()
        self.conn.execute(
            "INSERT INTO queue (tmdb_id, title, year, norm, watched_date, queued_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tmdb_id, title, _to_year(year), normalize(title), today, dt.datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()
        return {"queued": True, "detail": f"Queued {title} ({year}) with diary date {today}"}

    def pending(self):
        return self.conn.execute(
            "SELECT * FROM queue WHERE exported_at IS NULL ORDER BY queued_at"
        ).fetchall()

    def remove(self, tmdb_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM queue WHERE tmdb_id = ? AND exported_at IS NULL", (tmdb_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def export(self, out_path: str) -> int:
        rows = self.pending()
        if not rows:
            return 0
        with open(out_path, "w", newline="", encoding="utf-8") as f:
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

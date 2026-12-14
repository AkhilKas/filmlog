import csv
import datetime as dt
import os
import sqlite3
import uuid

import pytest

from urllib.parse import unquote, urlsplit

from filmlog.db import FilmDB, default_db_path, encode_password, normalize, parse_date, today


PG_URL = os.environ.get("FILMLOG_TEST_DATABASE_URL")


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path):
    """Every test using this runs against SQLite, and against Postgres when FILMLOG_TEST_DATABASE_URL is set."""
    if request.param == "sqlite":
        with FilmDB(tmp_path / "test.db") as database:
            yield database
        return
    if not PG_URL:
        pytest.skip("set FILMLOG_TEST_DATABASE_URL to run the Postgres tests")
    schema = f"test_{uuid.uuid4().hex[:12]}"  # a throwaway schema per test
    database = FilmDB(PG_URL, pg_schema=schema)
    try:
        yield database
    finally:
        database.conn.rollback()
        database.conn.execute(f"DROP SCHEMA {schema} CASCADE")
        database.conn.commit()
        database.close()


def seed(db, *films):
    db._ingest_rows([{"Name": t, "Year": str(y)} for t, y in films], "test")


# ---------- normalize ----------

@pytest.mark.parametrize("a, b", [
    ("Love & Other Drugs", "Love and Other Drugs"),
    ("The Godfather", "Godfather"),
    ("Amélie", "Amelie"),
    ("Spider-Man: No Way Home", "spider man no way home"),
])
def test_normalize_equivalents(a, b):
    assert normalize(a) == normalize(b)


def test_normalize_non_latin_titles_are_distinct_and_nonempty():
    keys = {normalize("기생충"), normalize("八佰"), normalize("Отец")}
    assert "" not in keys
    assert len(keys) == 3


# ---------- check ----------

def test_check_matches_title_within_one_year(db):
    seed(db, ("Heat", 1995))
    assert db.check(949, "Heat", 1996)["status"] == "already_logged"
    assert db.check(949, "Heat", 1997)["status"] == "not_logged"


def test_check_matches_original_title(db):
    seed(db, ("기생충", 2019))
    assert db.check(496243, "Parasite", 2019, "기생충")["status"] == "already_logged"


def test_non_latin_titles_do_not_collide(db):
    # Regression: every non-Latin title used to normalize to "" and match every other one.
    seed(db, ("八佰", 2020))
    assert db.check(496243, "Parasite", 2019, "기생충")["status"] == "not_logged"


def test_repairs_empty_norms_from_older_databases(tmp_path):
    path = tmp_path / "old.db"
    FilmDB(path).conn.execute("INSERT INTO logged (title, year, norm) VALUES ('八佰', 2020, '')").connection.commit()
    db = FilmDB(path)
    assert db.conn.execute("SELECT norm FROM logged").fetchone()[0] == normalize("八佰")
    assert db.check(496243, "Parasite", 2019, "기생충")["status"] == "not_logged"


# ---------- enqueue ----------

def test_enqueue_refuses_logged_film(db):
    seed(db, ("Heat", 1995))
    result = db.enqueue(949, "Heat", 1995)
    assert result["queued"] is False
    assert db.pending() == []


def test_enqueue_refuses_duplicate_queue(db):
    assert db.enqueue(438631, "Dune", 2021)["queued"] is True
    result = db.enqueue(438631, "Dune", 2021)
    assert result == {"queued": False, "status": "already_queued", "detail": result["detail"]}
    assert len(db.pending()) == 1


def test_exported_film_still_counts_as_logged(db, tmp_path):
    db.enqueue(438631, "Dune", 2021)
    db.export(tmp_path / "out.csv")
    assert db.check(438631, "Dune", 2021)["status"] == "already_queued"
    assert db.enqueue(438631, "Dune", 2021)["queued"] is False


# ---------- export ----------

def test_export_writes_letterboxd_csv(db, tmp_path):
    db.enqueue(438631, "Dune", 2021)
    out = tmp_path / "out.csv"
    assert db.export(out) == 1
    rows = list(csv.DictReader(out.open()))
    assert rows[0]["Title"] == "Dune" and rows[0]["tmdbID"] == "438631"
    assert db.pending() == []


def test_export_never_overwrites(db, tmp_path):
    out = tmp_path / "out.csv"
    out.write_text("an earlier export that was not uploaded yet")
    db.enqueue(438631, "Dune", 2021)
    with pytest.raises(FileExistsError):
        db.export(out)
    assert out.read_text() == "an earlier export that was not uploaded yet"
    assert len(db.pending()) == 1  # nothing was marked exported


# ---------- paths ----------

def test_db_path_expands_tilde(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FILMLOG_DB", "~/custom/filmlog.db")
    assert default_db_path() == tmp_path / "custom" / "filmlog.db"
    db = FilmDB()
    assert (tmp_path / "custom" / "filmlog.db").exists()
    assert isinstance(db.conn, sqlite3.Connection)


# ---------- watched dates ----------

TODAY = dt.date.today()


@pytest.mark.parametrize("value, expected", [
    ("today", TODAY),
    ("Yesterday", TODAY - dt.timedelta(days=1)),
    ("2024-03-09", dt.date(2024, 3, 9)),
    (dt.date(2024, 3, 9), dt.date(2024, 3, 9)),
])
def test_parse_date(value, expected):
    assert parse_date(value) == expected


@pytest.mark.parametrize("value", ["last night", "2024-13-01", "09/03/2024", (TODAY + dt.timedelta(days=1)).isoformat()])
def test_parse_date_rejects(value):
    with pytest.raises(ValueError):
        parse_date(value)


def test_enqueue_defaults_to_today(db):
    db.enqueue(949, "Heat", 1995)
    assert db.pending()[0]["watched_date"] == TODAY.isoformat()


def test_enqueue_with_watched_date(db):
    db.enqueue(949, "Heat", 1995, watched_date=dt.date(2024, 3, 9))
    assert db.pending()[0]["watched_date"] == "2024-03-09"


def test_enqueue_rejects_date_long_before_release(db):
    with pytest.raises(ValueError, match="before Dune"):
        db.enqueue(438631, "Dune", 2021, watched_date="2016-05-01")
    assert db.pending() == []
    # A festival screening the year before release is fine.
    assert db.enqueue(438631, "Dune", 2021, watched_date="2020-09-03")["queued"] is True


def test_set_date(db):
    db.enqueue(949, "Heat", 1995)
    assert db.set_date(949, "2024-03-09") == "Heat"
    assert db.pending()[0]["watched_date"] == "2024-03-09"


def test_set_date_only_changes_pending_films(db, tmp_path):
    assert db.set_date(949, "2024-03-09") is None  # not queued at all
    db.enqueue(949, "Heat", 1995)
    db.export(tmp_path / "out.csv")
    assert db.set_date(949, "2024-03-09") is None  # already exported


def test_set_date_validates(db):
    db.enqueue(438631, "Dune", 2021)
    with pytest.raises(ValueError):
        db.set_date(438631, "2016-01-01")
    assert db.pending()[0]["watched_date"] == TODAY.isoformat()


def test_export_uses_watched_date(db, tmp_path):
    db.enqueue(949, "Heat", 1995, watched_date="2024-03-09")
    out = tmp_path / "out.csv"
    db.export(out)
    assert next(csv.DictReader(out.open()))["WatchedDate"] == "2024-03-09"


# ---------- Supabase / Postgres support ----------

def test_seed_counts_only_new_films(db, tmp_path):
    csv_path = tmp_path / "watched.csv"
    csv_path.write_text("Date,Name,Year\n2024-01-01,Heat,1995\n2024-01-02,Parasite,2019\n")
    assert db.seed(csv_path) == 2
    assert db.seed(csv_path) == 0  # re-seeding is safe
    assert db.count_logged() == 2


def test_copy_from_local_database(db, tmp_path):
    with FilmDB(tmp_path / "local.db") as local:
        seed(local, ("Heat", 1995), ("기생충", 2019))
        local.enqueue(438631, "Dune", 2021, watched_date="2024-03-09")
        assert db.copy_from(local) == (2, 1)
        assert db.copy_from(local) == (0, 0)  # running it again adds nothing
    assert db.check(496243, "Parasite", 2019, "기생충")["status"] == "already_logged"
    assert db.pending()[0]["watched_date"] == "2024-03-09"


def test_export_csv_marks_nothing_until_asked(db):
    db.enqueue(949, "Heat", 1995, watched_date="2024-03-09")
    text, ids = db.export_csv()
    assert ids == [949]
    assert "Heat,1995,949,2024-03-09" in text
    assert len(db.pending()) == 1
    db.mark_exported(ids)
    assert db.pending() == []


def test_heartbeat_can_repeat(db):
    db.heartbeat()
    db.heartbeat()
    assert db._count("heartbeat") == 1


def test_timezone_decides_today(monkeypatch):
    # UTC+14 and UTC-11 are 25 hours apart, so they are never on the same date.
    monkeypatch.setenv("FILMLOG_TZ", "Pacific/Kiritimati")
    ahead = today()
    monkeypatch.setenv("FILMLOG_TZ", "Pacific/Pago_Pago")
    assert today() != ahead


# ---------- passwords with special characters in the database URL ----------

HOST = "aws-2-us-east-1.pooler.supabase.com:5432/postgres"


@pytest.mark.parametrize("password", ["ab&c/d_e}f", "p@ss/word?x#y", "plain123", "100%sure", "[brackets]:colon"])
def test_encode_password_makes_raw_passwords_parse(password):
    url = encode_password(f"postgresql://postgres.ref:{password}@{HOST}")
    parts = urlsplit(url)
    assert parts.hostname == "aws-2-us-east-1.pooler.supabase.com"
    assert parts.username == "postgres.ref"
    assert unquote(parts.password) == password


def test_encode_password_leaves_encoded_and_passwordless_urls_alone():
    encoded = f"postgresql://postgres.ref:ab%26c%2Fd@{HOST}"
    assert encode_password(encoded) == encoded
    assert encode_password(f"postgresql://postgres@{HOST}") == f"postgresql://postgres@{HOST}"
    assert encode_password("postgresql://localhost/postgres") == "postgresql://localhost/postgres"


def test_connects_with_unencoded_special_password():
    """End to end: a password like Supabase's, pasted into the URL as-is."""
    if not PG_URL:
        pytest.skip("set FILMLOG_TEST_DATABASE_URL to run the Postgres tests")
    import psycopg

    role, password = f"u_{uuid.uuid4().hex[:10]}", "a/b&c}_d@e?f#g"
    admin = psycopg.connect(PG_URL, autocommit=True)
    admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    admin.execute(f"GRANT CREATE ON DATABASE {admin.info.dbname} TO {role}")
    schema = f"test_{uuid.uuid4().hex[:12]}"
    try:
        parts = urlsplit(PG_URL)
        raw_url = f"postgresql://{role}:{password}@{parts.hostname}:{parts.port or 5432}{parts.path}"
        with FilmDB(raw_url, pg_schema=schema) as database:
            database.enqueue(949, "Heat", 1995)
            assert len(database.pending()) == 1
    finally:
        admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.execute(f"REVOKE CREATE ON DATABASE {admin.info.dbname} FROM {role}")
        admin.execute(f"DROP ROLE {role}")
        admin.close()


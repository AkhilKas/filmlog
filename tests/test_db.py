import csv
import sqlite3

import pytest

from filmlog.db import FilmDB, default_db_path, normalize


@pytest.fixture
def db(tmp_path):
    return FilmDB(tmp_path / "test.db")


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

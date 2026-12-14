import os

import pytest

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

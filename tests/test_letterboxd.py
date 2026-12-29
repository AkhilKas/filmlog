import pytest

from filmlog.db import FilmDB
from filmlog.letterboxd import feed_url, parse_feed

FEED = """<?xml version='1.0' encoding='utf-8'?>
<rss version="2.0" xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org">
  <channel>
    <title>Letterboxd - Someone</title>
    <item>
      <title>Heat, 1995</title>
      <letterboxd:watchedDate>2026-12-20</letterboxd:watchedDate>
      <letterboxd:rewatch>No</letterboxd:rewatch>
      <letterboxd:filmTitle>Heat</letterboxd:filmTitle>
      <letterboxd:filmYear>1995</letterboxd:filmYear>
      <tmdb:movieId>949</tmdb:movieId>
    </item>
    <item>
      <title>Parasite, 2019</title>
      <letterboxd:watchedDate>2026-12-18</letterboxd:watchedDate>
      <letterboxd:filmTitle>Parasite</letterboxd:filmTitle>
      <letterboxd:filmYear>2019</letterboxd:filmYear>
      <tmdb:movieId>496243</tmdb:movieId>
    </item>
    <item>
      <title>A list: favourites</title>
      <description>Lists have no film fields.</description>
    </item>
  </channel>
</rss>"""


def test_parse_feed_reads_diary_entries_and_skips_lists():
    assert parse_feed(FEED) == [
        {"title": "Heat", "year": 1995, "tmdb_id": 949, "watched_date": "2026-12-20"},
        {"title": "Parasite", "year": 2019, "tmdb_id": 496243, "watched_date": "2026-12-18"},
    ]


def test_feed_url_validates_username():
    assert feed_url("darth_vader06") == "https://letterboxd.com/darth_vader06/rss/"
    for bad in ("", "a", "../etc", "name/rss", "x" * 16):
        with pytest.raises(ValueError):
            feed_url(bad)


def test_sync_watched_adds_history_and_clears_pending(tmp_path):
    with FilmDB(tmp_path / "t.db") as db:
        db.enqueue(949, "Heat", 1995, watched_date="2026-12-20")
        db.enqueue(603, "The Matrix", 1999, watched_date="2026-12-19")
        added, cleared = db.sync_watched(parse_feed(FEED))
        assert (added, cleared) == (2, ["Heat"])
        assert [r["title"] for r in db.pending()] == ["The Matrix"]  # Heat won't be uploaded twice
        assert db.check(496243, "Parasite", 2019)["status"] == "already_logged"
        assert db.sync_watched(parse_feed(FEED)) == (0, [])  # running again changes nothing

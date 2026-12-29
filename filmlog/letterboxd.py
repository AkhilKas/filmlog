"""Read a member's public Letterboxd diary feed (letterboxd.com/<username>/rss/).

Letterboxd has no API for personal projects, but every profile publishes an RSS feed of its
latest diary entries, with each film's TMDB id. filmlog reads it to learn about films logged
directly on Letterboxd. It never writes to Letterboxd: uploads go through letterboxd.com/import.
"""
import re
import urllib.request
import xml.etree.ElementTree as ET

NS = {"letterboxd": "https://letterboxd.com", "tmdb": "https://themoviedb.org"}
USERNAME = re.compile(r"[A-Za-z0-9_]{2,15}")
USER_AGENT = "filmlog (personal diary sync)"


def feed_url(username: str) -> str:
    if not USERNAME.fullmatch(username):
        raise ValueError(f"{username!r} doesn't look like a Letterboxd username")
    return f"https://letterboxd.com/{username}/rss/"


def parse_feed(xml: bytes | str) -> list[dict]:
    """Diary entries in the feed: title, year, tmdb_id, watched_date. Lists and other items are skipped."""
    entries = []
    for item in ET.fromstring(xml).iter("item"):
        title = (item.findtext("letterboxd:filmTitle", namespaces=NS) or "").strip()
        tmdb = (item.findtext("tmdb:movieId", namespaces=NS) or "").strip()
        if not title or not tmdb.isdigit():
            continue
        year = (item.findtext("letterboxd:filmYear", namespaces=NS) or "").strip()
        entries.append({
            "title": title,
            "year": int(year) if year.isdigit() else None,
            "tmdb_id": int(tmdb),
            "watched_date": (item.findtext("letterboxd:watchedDate", namespaces=NS) or "").strip() or None,
        })
    return entries


def fetch_feed(username: str, timeout: float = 20) -> list[dict]:
    request = urllib.request.Request(feed_url(username), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return parse_feed(response.read())

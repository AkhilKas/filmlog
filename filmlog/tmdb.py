"""Thin TMDB client. Letterboxd matches imports on TMDB IDs, so this is the source of truth for which film you mean."""
import os

import requests

BASE = "https://api.themoviedb.org/3"


def _auth():
    token = os.environ.get("TMDB_READ_TOKEN")  # v4 "API Read Access Token"
    key = os.environ.get("TMDB_API_KEY")       # v3 key, also fine
    if token:
        return {"Authorization": f"Bearer {token}"}, {}
    if key:
        return {}, {"api_key": key}
    raise RuntimeError("Set TMDB_READ_TOKEN or TMDB_API_KEY (free at themoviedb.org/settings/api)")


def search_movies(query: str, year: int | None = None, limit: int = 6) -> list[dict]:
    headers, params = _auth()
    params.update({"query": query, "include_adult": "false"})
    if year:
        params["year"] = year
    r = requests.get(f"{BASE}/search/movie", headers=headers, params=params, timeout=15)
    r.raise_for_status()
    out = []
    for m in r.json().get("results", [])[:limit]:
        date = m.get("release_date") or ""
        out.append({
            "tmdb_id": m["id"],
            "title": m.get("title"),
            "original_title": m.get("original_title"),
            "year": int(date[:4]) if date[:4].isdigit() else None,
            "popularity": round(m.get("popularity", 0), 1),
            "overview": (m.get("overview") or "")[:200],
        })
    return out

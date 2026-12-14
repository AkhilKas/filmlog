"""The agent: a Claude tool-use loop over four tools (TMDB search, cache check, queue, ask the user)."""
import datetime as dt
import json
import os

import anthropic

from . import tmdb
from .db import FilmDB

MODEL = os.environ.get("FILMLOG_MODEL", "claude-sonnet-5-5")
MAX_TURNS = 12

SYSTEM = """You log films to the user's Letterboxd diary. Today is {today}.

For each film the user mentions:
1. Call search_tmdb to find the exact film. Use a year if the user gave one.
2. If more than one result is a plausible match (remakes, same-name films, sequels) and the user's
   words don't settle it, call ask_user with a short question listing the options by title and year.
   Pick on your own only when one result is clearly what they mean.
3. Call check_logged for the chosen film.
4. If it is not logged, call queue_film. If it is already logged or already queued, skip it: rewatches
   are never added.

The diary date is always today; you do not choose it. Never queue a film you have not matched on TMDB.
Finish with one short line per film: queued, skipped (already logged), or not found."""

TOOLS = [
    {
        "name": "search_tmdb",
        "description": "Search TMDB for a movie. Returns candidates with tmdb_id, title, original_title, year, popularity and a short overview.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Film title to search for"},
                "year": {"type": "integer", "description": "Release year, only if known"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "check_logged",
        "description": "Check whether a film is already on the user's Letterboxd or already waiting in the upload queue. tmdb_id must come from a search_tmdb result in this conversation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tmdb_id": {"type": "integer"},
                "title": {"type": "string"},
                "year": {"type": "integer"},
                "original_title": {"type": "string"},
            },
            "required": ["tmdb_id", "title"],
        },
    },
    {
        "name": "queue_film",
        "description": "Add a film to the upload queue as a diary entry dated today. tmdb_id must come from a search_tmdb result in this conversation; title and year are taken from TMDB. Refuses films that are already logged or queued.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tmdb_id": {"type": "integer"},
                "title": {"type": "string"},
                "year": {"type": "integer"},
                "original_title": {"type": "string"},
            },
            "required": ["tmdb_id", "title"],
        },
    },
    {
        "name": "ask_user",
        "description": "Ask the user a short clarifying question, e.g. which of several same-name films they watched.",
        "input_schema": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    },
]


class FilmAgent:
    def __init__(self, db: FilmDB, ask=input, verbose: bool = False):
        self.db = db
        self.ask = ask
        self.verbose = verbose
        self.client = anthropic.Anthropic()
        # TMDB results seen in the current request, by id. Only these can be checked or queued,
        # and their TMDB title/year are used instead of whatever the model passes back.
        self.seen: dict[int, dict] = {}

    def _matched(self, tmdb_id) -> dict | None:
        try:
            return self.seen.get(int(tmdb_id))
        except (TypeError, ValueError):
            return None

    def _run_tool(self, name: str, args: dict):
        if name == "search_tmdb":
            results = tmdb.search_movies(args["query"], args.get("year"))
            for film in results:
                self.seen[film["tmdb_id"]] = film
            return results
        if name in ("check_logged", "queue_film"):
            film = self._matched(args.get("tmdb_id"))
            if film is None:
                # Hard guardrail: never act on an id the model did not get from search_tmdb.
                return {
                    "queued": False,
                    "error": f"tmdb_id {args.get('tmdb_id')} did not come from search_tmdb in this request; search first",
                }
            title = film["title"] or film["original_title"] or args.get("title") or ""
            action = self.db.check if name == "check_logged" else self.db.enqueue
            return action(film["tmdb_id"], title, film["year"], film["original_title"])
        if name == "ask_user":
            return {"answer": self.ask(f"\n{args['question']}\n> ")}
        return {"error": f"unknown tool {name}"}

    def handle(self, user_text: str) -> str:
        messages = [{"role": "user", "content": user_text}]
        self.seen = {}
        system = SYSTEM.format(today=dt.date.today().isoformat())

        for _ in range(MAX_TURNS):
            resp = self.client.messages.create(
                model=MODEL, max_tokens=1024, system=system, tools=TOOLS, messages=messages
            )
            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text").strip()

            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                try:
                    out = self._run_tool(block.name, block.input)
                    is_error = False
                except Exception as e:  # surface API/network errors to the model instead of crashing
                    out, is_error = {"error": str(e)}, True
                if self.verbose:
                    print(f"  [{block.name}] {json.dumps(block.input)} -> {json.dumps(out)[:300]}")
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": json.dumps(out),
                    "is_error": is_error,
                })
            messages.append({"role": "user", "content": results})

        return "Stopped after too many steps; check the queue with `filmlog queue`."

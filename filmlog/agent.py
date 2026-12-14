"""The agent: a Gemini function-calling loop over four tools (TMDB search, cache check, queue, ask the user)."""
import datetime as dt
import json
import os

from google import genai
from google.genai import types

from . import tmdb
from .db import FilmDB, today

MODEL = os.environ.get("FILMLOG_MODEL", "gemini-3.5-flash-lite")
MAX_TURNS = 12

SYSTEM = """You log films to the user's Letterboxd diary. Today is {weekday} {today}.

For each film the user mentions:
1. Call search_tmdb to find the exact film. Use a year if the user gave one.
2. If more than one result is a plausible match (remakes, same-name films, sequels) and the user's
   words don't settle it, call ask_user with a short question listing the options by title and year.
   Pick on your own only when one result is clearly what they mean.
3. Call check_logged for the chosen film.
4. If it is not logged, call queue_film. If it is already logged or already queued, skip it: rewatches
   are never added.

{dates}
Never queue a film you have not matched on TMDB.
Finish with one short line per film: queued, skipped (already logged), or not found."""

# Terminal: the date comes from the --date flag only.
DATES_FIXED = """The diary date for this request is {diary_date}. It is set by the user's command, not by you, and you
cannot change it. If the user's message says they watched on a different day (e.g. "last night", "on Saturday"),
still queue it, then add one line:
"Diary date is {diary_date}; to change it: filmlog set-date TMDB_ID YYYY-MM-DD", with TMDB_ID replaced by
the film's actual tmdb_id (e.g. filmlog set-date 949 2026-12-13)."""

# Chat (Discord): the date comes from the user's words; filmlog validates it and shows it back.
DATES_CHAT = """Diary dates come from the user's own words. If they say when they watched a film ("yesterday", "last night",
"on Saturday", "Dec 3"), pass that day to queue_film as watched_date (YYYY-MM-DD), worked out from today's date
above: "last night" means yesterday, and a weekday means the most recent such day up to and including today.
If they don't say when, leave watched_date out; it then defaults to today. Never invent a date.
If queue_film rejects a date, tell the user why; don't retry with a different date."""

TOOLS = [
    {
        "name": "search_tmdb",
        "description": "Search TMDB for a movie. Returns candidates with tmdb_id, title, original_title, year, popularity and a short overview.",
        "parameters": {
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
        "parameters": {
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
        "description": "Add a film to the upload queue as a diary entry on the diary date for this request. tmdb_id must come from a search_tmdb result in this conversation; title and year are taken from TMDB. Refuses films that are already logged or queued.",
        "parameters": {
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
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    },
]

WATCHED_DATE_PARAM = {
    "type": "string",
    "description": "Day the user said they watched it, as YYYY-MM-DD. Leave out if they didn't say.",
}


def gemini_tools(dates_from_chat: bool) -> list[types.Tool]:
    declarations = []
    for t in TOOLS:
        params = t["parameters"]
        if dates_from_chat and t["name"] == "queue_film":
            params = {**params, "properties": {**params["properties"], "watched_date": WATCHED_DATE_PARAM}}
        declarations.append(
            types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=params)
        )
    return [types.Tool(function_declarations=declarations)]


def ask_in_terminal(question: str) -> str:
    return input(f"\n{question}\n> ")


class FilmAgent:
    def __init__(self, db: FilmDB, ask=ask_in_terminal, verbose: bool = False, client=None,
                 watched_date: dt.date | None = None, dates_from_chat: bool = False):
        """watched_date: fixed diary date for every film (None: today).
        dates_from_chat: instead, let the model pass the date the user wrote ("yesterday"); filmlog validates it.
        """
        self.db = db
        self.watched_date = watched_date
        self.dates_from_chat = dates_from_chat
        # Films queued by the last handle() call, as filmlog recorded them (not as the model describes them).
        self.queued: list[dict] = []
        self.ask = ask
        self.verbose = verbose
        # Reads GEMINI_API_KEY (or GOOGLE_API_KEY). Retries rate limits and "high demand" errors with backoff.
        self.client = client or genai.Client(http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(
            attempts=5, initial_delay=2, max_delay=30, http_status_codes=[429, 500, 502, 503, 504],
        )))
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
            # Gemini sends JSON numbers as floats (2019.0); TMDB wants a plain year.
            year = int(args["year"]) if args.get("year") else None
            results = tmdb.search_movies(args["query"], year)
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
            if name == "check_logged":
                return self.db.check(film["tmdb_id"], title, film["year"], film["original_title"])
            day = args.get("watched_date") if self.dates_from_chat else self.watched_date
            result = self.db.enqueue(film["tmdb_id"], title, film["year"], film["original_title"], day)
            if result.get("queued"):
                self.queued.append(result)
            return result
        if name == "ask_user":
            return {"answer": self.ask(args["question"])}
        return {"error": f"unknown tool {name}"}

    def handle(self, user_text: str) -> str:
        self.seen = {}
        self.queued = []
        now = today()
        if self.dates_from_chat:
            dates = DATES_CHAT
        else:
            dates = DATES_FIXED.format(diary_date=(self.watched_date or now).isoformat())
        contents = [types.Content(role="user", parts=[types.Part.from_text(text=user_text)])]
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM.format(weekday=now.strftime("%A"), today=now.isoformat(), dates=dates),
            tools=gemini_tools(self.dates_from_chat),
            # We run the tools ourselves so the guardrails above always apply.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        for _ in range(MAX_TURNS):
            resp = self.client.models.generate_content(model=MODEL, contents=contents, config=config)
            if not resp.candidates or resp.candidates[0].content is None:
                return "The model returned no answer (it may have been blocked); nothing was queued."

            calls = resp.function_calls or []
            if not calls:
                return (resp.text or "").strip()

            # Keep the model's turn exactly as returned: Gemini 3 needs its thought signatures back.
            contents.append(resp.candidates[0].content)

            parts = []
            for call in calls:
                args = dict(call.args or {})
                try:
                    out = self._run_tool(call.name, args)
                except Exception as e:  # surface API/network errors to the model instead of crashing
                    out = {"error": str(e)}
                if self.verbose:
                    print(f"  [{call.name}] {json.dumps(args)} -> {json.dumps(out)[:300]}")
                parts.append(types.Part(function_response=types.FunctionResponse(
                    id=call.id,
                    name=call.name,
                    response=out if isinstance(out, dict) else {"result": out},
                )))
            # Function results go back in a "user" turn: the Gemini API only accepts user/model roles.
            contents.append(types.Content(role="user", parts=parts))

        return "Stopped after too many steps; check the queue with `filmlog queue`."

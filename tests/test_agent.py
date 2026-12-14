import datetime as dt

import pytest
from google.genai import types

from filmlog import agent as agent_mod
from filmlog.agent import FilmAgent
from filmlog.db import FilmDB

HEAT = {"tmdb_id": 949, "title": "Heat", "original_title": "Heat", "year": 1995, "popularity": 50.0, "overview": ""}


class FakeModels:
    """Stands in for client.models: replays scripted Gemini responses and records each request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def generate_content(self, model, contents, config):
        self.requests.append(list(contents))
        return self.responses.pop(0)


class FakeClient:
    def __init__(self, responses):
        self.models = FakeModels(responses)


def calls(*function_calls):
    parts = [types.Part(function_call=types.FunctionCall(id=f"c{i}", name=name, args=args))
             for i, (name, args) in enumerate(function_calls)]
    return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=parts))])


def text(t):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part.from_text(text=t)]))]
    )


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    searches = []

    def fake_search(query, year=None):
        searches.append((query, year))
        return [HEAT]

    monkeypatch.setattr(agent_mod.tmdb, "search_movies", fake_search)

    def make(responses=()):
        agent = FilmAgent(FilmDB(tmp_path / "test.db"), client=FakeClient(responses))
        agent.searches = searches
        return agent

    return make


# ---------- guardrail: only films returned by TMDB search ----------

def test_queue_refuses_id_not_returned_by_search(make_agent):
    agent = make_agent()
    result = agent._run_tool("queue_film", {"tmdb_id": 12345, "title": "Made Up", "year": 2020})
    assert result["queued"] is False
    assert agent.db.pending() == []


def test_check_refuses_id_not_returned_by_search(make_agent):
    assert "error" in make_agent()._run_tool("check_logged", {"tmdb_id": 949, "title": "Heat"})


def test_queue_uses_tmdb_data_not_model_input(make_agent):
    agent = make_agent()
    agent._run_tool("search_tmdb", {"query": "heat"})
    result = agent._run_tool("queue_film", {"tmdb_id": 949, "title": "Heet", "year": 2003})
    assert result["queued"] is True
    row = agent.db.pending()[0]
    assert (row["title"], row["year"]) == ("Heat", 1995)


def test_float_numbers_from_gemini_are_accepted(make_agent):
    # Gemini returns JSON numbers as floats.
    agent = make_agent()
    agent._run_tool("search_tmdb", {"query": "heat", "year": 1995.0})
    assert agent.searches == [("heat", 1995)]
    assert agent._run_tool("queue_film", {"tmdb_id": 949.0, "title": "Heat"})["queued"] is True


# ---------- the full Gemini loop ----------

def test_handle_runs_tools_and_returns_final_text(make_agent):
    agent = make_agent([
        calls(("search_tmdb", {"query": "Heat"})),
        calls(("check_logged", {"tmdb_id": 949, "title": "Heat"}), ("queue_film", {"tmdb_id": 949, "title": "Heat"})),
        text("Heat (1995): queued"),
    ])
    assert agent.handle("watched Heat") == "Heat (1995): queued"
    assert [r["title"] for r in agent.db.pending()] == ["Heat"]

    # The last request carries the model's turns back unchanged and answers every call by id.
    history = agent.client.models.requests[-1]
    assert [c.role for c in history] == ["user", "model", "user", "model", "user"]
    answers = history[-1].parts
    assert [(p.function_response.id, p.function_response.name) for p in answers] == [
        ("c0", "check_logged"), ("c1", "queue_film")
    ]


def test_handle_wraps_list_results_for_gemini(make_agent):
    agent = make_agent([calls(("search_tmdb", {"query": "Heat"})), text("done")])
    agent.handle("Heat")
    response = agent.client.models.requests[-1][-1].parts[0].function_response.response
    assert response == {"result": [HEAT]}


def test_handle_reports_blocked_response(make_agent):
    agent = make_agent([types.GenerateContentResponse(candidates=[])])
    assert "no answer" in agent.handle("Heat")
    assert agent.db.pending() == []


def test_handle_stops_after_max_turns(make_agent):
    agent = make_agent([calls(("search_tmdb", {"query": "Heat"}))] * agent_mod.MAX_TURNS)
    assert "too many steps" in agent.handle("Heat")


# ---------- watched dates ----------


def test_agent_queues_with_its_watched_date(make_agent):
    agent = make_agent()
    agent.watched_date = dt.date(2024, 3, 9)
    agent._run_tool("search_tmdb", {"query": "heat"})
    agent._run_tool("queue_film", {"tmdb_id": 949, "title": "Heat"})
    assert agent.db.pending()[0]["watched_date"] == "2024-03-09"


def test_system_prompt_states_the_diary_date(make_agent):
    seen = {}

    class Recording(FakeModels):
        def generate_content(self, model, contents, config):
            seen["system"] = config.system_instruction
            return super().generate_content(model, contents, config)

    agent = make_agent([text("done")])
    agent.client.models = Recording([text("done")])
    agent.watched_date = dt.date(2024, 3, 9)
    agent.handle("Heat")
    assert "Diary date for this request: 2024-03-09" in seen["system"]

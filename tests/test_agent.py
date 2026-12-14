import pytest

from filmlog import agent as agent_mod
from filmlog.agent import FilmAgent
from filmlog.db import FilmDB

HEAT = {"tmdb_id": 949, "title": "Heat", "original_title": "Heat", "year": 1995, "popularity": 50.0, "overview": ""}


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")  # the client is built but never called
    monkeypatch.setattr(agent_mod.tmdb, "search_movies", lambda query, year=None: [HEAT])
    return FilmAgent(FilmDB(tmp_path / "test.db"))


def test_queue_refuses_id_not_returned_by_search(agent):
    result = agent._run_tool("queue_film", {"tmdb_id": 12345, "title": "Made Up", "year": 2020})
    assert result["queued"] is False
    assert agent.db.pending() == []


def test_check_refuses_id_not_returned_by_search(agent):
    assert "error" in agent._run_tool("check_logged", {"tmdb_id": 949, "title": "Heat"})


def test_queue_uses_tmdb_data_not_model_input(agent):
    agent._run_tool("search_tmdb", {"query": "heat"})
    result = agent._run_tool("queue_film", {"tmdb_id": 949, "title": "Heet", "year": 2003})
    assert result["queued"] is True
    row = agent.db.pending()[0]
    assert (row["title"], row["year"]) == ("Heat", 1995)


def test_string_tmdb_id_from_model_is_accepted(agent):
    agent._run_tool("search_tmdb", {"query": "heat"})
    assert agent._run_tool("queue_film", {"tmdb_id": "949", "title": "Heat"})["queued"] is True

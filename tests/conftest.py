import pytest

# Settings that would point tests at real services or data. A developer's shell often has them set
# (e.g. FILMLOG_DATABASE_URL for Supabase), so every test starts without them; tests that need one set it.
REAL_SETTINGS = (
    "FILMLOG_DATABASE_URL",
    "FILMLOG_DB",
    "FILMLOG_TZ",
    "FILMLOG_MODEL",
    "DISCORD_TOKEN",
    "DISCORD_OWNER_ID",
    "DISCORD_CHANNEL_ID",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "TMDB_API_KEY",
    "TMDB_READ_TOKEN",
    "LETTERBOXD_USERNAME",
    "FILMLOG_EXPORT_DAY",
    "FILMLOG_EXPORT_TIME",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in REAL_SETTINGS:
        monkeypatch.delenv(key, raising=False)

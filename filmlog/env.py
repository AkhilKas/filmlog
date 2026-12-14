"""Minimal .env loader, so the documented .env file works without extra dependencies."""
import os
import re
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def _parse_value(raw: str) -> str:
    if raw[:1] in ("'", '"'):
        quote = raw[0]
        end = raw.find(quote, 1)
        return raw[1:end] if end != -1 else raw[1:]
    # Unquoted: a '#' after whitespace starts a comment, as in .env.example.
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def load_env(paths=None) -> list[Path]:
    """Load KEY=value lines into os.environ without overriding variables that are already set.

    Looks at ./.env, then ~/.filmlog/.env. Returns the files that were read.
    """
    if paths is None:
        paths = [Path.cwd() / ".env", Path.home() / ".filmlog" / ".env"]
    loaded = []
    for path in map(Path, paths):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = _LINE.match(line)
            if m:
                os.environ.setdefault(m.group(1), _parse_value(m.group(2)))
        loaded.append(path)
    return loaded

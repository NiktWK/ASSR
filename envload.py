"""Minimal stdlib-only loader for the project's ``.env`` file.

The bot, the orchestrator and the tools all read secrets (e.g.
``TELEGRAM_BOT_TOKEN``) from the process environment. This module copies them
from ``PROJECT/.env`` into ``os.environ`` so a plain ``python3 tg_bot.py`` also
picks them up. Variables already present in the environment win, so a shell
``export`` overrides the file.

Supported syntax per line: ``KEY=VALUE``, an optional ``export `` prefix, blank
lines and full-line ``#`` comments, and matching single/double quotes around the
value.
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
ENV_FILE = PROJECT / ".env"


def load(path: Path | None = None) -> int:
    """Fill ``os.environ`` from a ``.env`` file (existing variables win).

    Returns the number of variables actually added. Missing file is not an error.
    """
    source = path or ENV_FILE
    try:
        text = source.read_text("utf-8")
    except OSError:
        return 0
    applied = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier() or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value
        applied += 1
    return applied

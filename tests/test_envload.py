"""Tests for the stdlib-only .env loader."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import envload


def _write(text: str) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="envload-"))
    path = tmp / ".env"
    path.write_text(text, "utf-8")
    return path


class LoadTest(unittest.TestCase):
    def test_parses_values(self) -> None:
        path = _write(
            "# comment\n"
            "\n"
            "TELEGRAM_BOT_TOKEN=123:ABC\n"
            "export TELEGRAM_ALLOWED_CHAT_ID='42'\n"
            'QUOTED="hello world"\n'
            "EMPTY=\n"
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            applied = envload.load(path)
            self.assertEqual(applied, 4)
            self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], "123:ABC")
            self.assertEqual(os.environ["TELEGRAM_ALLOWED_CHAT_ID"], "42")
            self.assertEqual(os.environ["QUOTED"], "hello world")
            self.assertEqual(os.environ["EMPTY"], "")

    def test_existing_env_wins(self) -> None:
        path = _write("TEAM_DB=/from/file.db\n")
        with mock.patch.dict(os.environ, {"TEAM_DB": "/from/shell.db"}, clear=True):
            applied = envload.load(path)
            self.assertEqual(applied, 0)
            self.assertEqual(os.environ["TEAM_DB"], "/from/shell.db")

    def test_ignores_junk(self) -> None:
        path = _write("no_equals_here\n=noname\n1BAD=x\nBAD-KEY=y\n")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(envload.load(path), 0)

    def test_missing_file(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(envload.load(Path("/nonexistent/.env")), 0)


if __name__ == "__main__":
    unittest.main()

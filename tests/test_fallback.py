"""Tests for the spare-model switch: one turn on failure, primary again next turn."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import settings
import team
import team_db

PRIMARY = {"providerID": "anymodel", "modelID": "primary"}
BACKUP = {"providerID": "anymodel", "modelID": "backup"}


def _ok(model: dict | None = None):
    info = {"providerID": model["providerID"], "modelID": model["modelID"]} if model else {}
    return {"info": info, "parts": [{"type": "text", "text": "ok"}]}


class PromptFallbackTest(unittest.TestCase):
    def _client(self) -> team.OpenCode:
        return team.OpenCode("http://x", timeout=1)

    def test_primary_success_does_not_touch_fallback(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            return _ok(PRIMARY)

        client._run_turn = fake_turn
        result = client.prompt(
            "sid", "developer-build", "hi", attempts=1, stall_timeout=0,
            model=PRIMARY, fallback_model=BACKUP,
        )
        self.assertEqual(team.extract_text(result), "ok")
        self.assertEqual(calls, [PRIMARY])

    def test_provider_error_switches_to_fallback(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            if len(calls) == 1:
                return {"info": {"error": {"name": "APIError", "data": {}}}, "parts": []}
            return _ok(BACKUP)

        client._run_turn = fake_turn
        result = client.prompt(
            "sid", "developer-build", "hi", attempts=1, stall_timeout=0,
            model=PRIMARY, fallback_model=BACKUP,
        )
        self.assertEqual(team.extract_text(result), "ok")
        self.assertEqual(calls, [PRIMARY, BACKUP])

    def test_stall_switches_to_fallback(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            if len(calls) == 1:
                raise team.OpenCodeError("ход завис")
            return _ok(BACKUP)

        client._run_turn = fake_turn
        with mock.patch.object(team.time, "sleep"):
            result = client.prompt(
                "sid", "developer-build", "hi", attempts=1, stall_timeout=1,
                model=PRIMARY, fallback_model=BACKUP,
            )
        self.assertEqual(team.extract_text(result), "ok")
        self.assertEqual(calls, [PRIMARY, BACKUP])

    def test_retryable_primary_error_retries_then_falls_back(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            if len(calls) <= 2:
                raise team.OpenCodeError("сеть: timed out", retryable=True)
            return _ok(BACKUP)

        client._run_turn = fake_turn
        with mock.patch.object(team.time, "sleep"):
            result = client.prompt(
                "sid", "developer-build", "hi", attempts=2, stall_timeout=0,
                model=PRIMARY, fallback_model=BACKUP,
            )
        self.assertEqual(team.extract_text(result), "ok")
        self.assertEqual(calls, [PRIMARY, PRIMARY, BACKUP])

    def test_both_models_fail_raises(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            raise team.OpenCodeError("ход завис")

        client._run_turn = fake_turn
        with self.assertRaises(team.OpenCodeError):
            client.prompt(
                "sid", "developer-build", "hi", attempts=1, stall_timeout=0,
                model=PRIMARY, fallback_model=BACKUP,
            )
        self.assertEqual(calls, [PRIMARY, BACKUP])

    def test_fallback_equal_to_primary_is_ignored(self) -> None:
        client = self._client()
        calls = []

        def fake_turn(session_id, body, stall_timeout):
            calls.append(body.get("model"))
            return _ok(PRIMARY)

        client._run_turn = fake_turn
        client.prompt(
            "sid", "developer-build", "hi", attempts=1, stall_timeout=0,
            model=PRIMARY, fallback_model=dict(PRIMARY),
        )
        self.assertEqual(calls, [PRIMARY])


class SendFallbackTest(unittest.TestCase):
    def _orchestrator(self):
        tmp = Path(tempfile.mkdtemp(prefix="fallback-"))
        db = tmp / "state.db"
        team_db.init(db)
        conn = team_db.connect(db)
        for role in team.ROLES:
            team_db.set_session(conn, role, f"ses_{role}")
        conn.close()
        sessions = {role: f"ses_{role}" for role in team.ROLES}
        orch = team.Orchestrator(
            "t", {"url": "http://x", "password": ""}, sessions,
            timeout=1, db_path=db, run_dir=tmp,
        )
        return orch

    def test_next_turn_uses_primary_again(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.calls = []

            def prompt(self, *args, **kwargs):
                self.calls.append((kwargs.get("model"), kwargs.get("fallback_model")))
                return _ok(BACKUP)

        client = Client()
        orch = self._orchestrator()
        orch.client = client
        try:
            with mock.patch.object(team, "agent_profile_model", return_value=PRIMARY), \
                 mock.patch.object(settings, "fallback_for", return_value="anymodel/backup"), \
                 mock.patch.object(settings, "fallback_after", return_value=300), \
                 mock.patch.object(settings, "compact_threshold", return_value=0):
                orch.send("developer", "build", "first")
                orch.send("developer", "build", "second")
        finally:
            orch.conn.close()
        self.assertEqual(
            client.calls,
            [(PRIMARY, BACKUP), (PRIMARY, BACKUP)],
        )

    def test_profile_override_is_used(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.kwargs = {}

            def prompt(self, *args, **kwargs):
                self.kwargs = kwargs
                return _ok(PRIMARY)

        client = Client()
        orch = self._orchestrator()
        orch.client = client
        try:
            with mock.patch.object(team, "agent_profile_model", return_value=PRIMARY), \
                 mock.patch.object(
                     settings, "fallback_for", return_value="anymodel/profile-backup"
                 ) as fallback_for, \
                 mock.patch.object(settings, "fallback_after", return_value=300), \
                 mock.patch.object(settings, "compact_threshold", return_value=0):
                orch.send("developer", "build", "msg")
        finally:
            orch.conn.close()
        fallback_for.assert_called_once_with("developer-build")
        self.assertEqual(
            client.kwargs.get("fallback_model"),
            {"providerID": "anymodel", "modelID": "profile-backup"},
        )

    def test_without_fallback_keeps_default_timeout(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.kwargs = {}

            def prompt(self, *args, **kwargs):
                self.kwargs = kwargs
                return _ok(PRIMARY)

        client = Client()
        orch = self._orchestrator()
        orch.client = client
        try:
            with mock.patch.object(team, "agent_profile_model", return_value=PRIMARY), \
                 mock.patch.object(settings, "fallback_for", return_value=None), \
                 mock.patch.object(settings, "compact_threshold", return_value=0):
                orch.send("developer", "build", "msg")
        finally:
            orch.conn.close()
        self.assertEqual(client.kwargs.get("model"), PRIMARY)
        self.assertIsNone(client.kwargs.get("fallback_model"))
        self.assertEqual(client.kwargs.get("stall_timeout"), 600)


if __name__ == "__main__":
    unittest.main()

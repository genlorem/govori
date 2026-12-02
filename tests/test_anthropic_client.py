"""Anthropic client: OAuth subscription token preferred over pay-as-you-go key."""
import importlib.util
from pathlib import Path
from unittest import mock

import pytest

# test_server.py swaps sys.modules["govori.notes"] for a mock at import time;
# load the real module from its file so the order of test files does not matter.
_spec = importlib.util.spec_from_file_location(
    "govori._notes_under_test", Path(__file__).parent.parent / "govori" / "notes.py")
notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(notes)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_OAUTH_TOKEN_2", raising=False)
    notes._anthropic_client = None
    yield
    notes._anthropic_client = None


def test_oauth_token_preferred_and_identity_prepended(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN", "oauth-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-x")
    with mock.patch.object(notes, "Anthropic") as A:
        client = notes._get_anthropic_client()
        kwargs = A.call_args.kwargs
        assert kwargs["auth_token"] == "oauth-x"
        assert kwargs["api_key"] is None
        assert kwargs["default_headers"]["anthropic-beta"] == "oauth-2025-04-20"
        client.messages.create(model="m", max_tokens=1, system="router", messages=[])
        sent = A.return_value.messages.create.call_args.kwargs["system"]
        assert sent[0]["text"] == notes.CLAUDE_CODE_IDENTITY
        assert sent[1] == {"type": "text", "text": "router"}


def test_api_key_fallback(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-x")
    with mock.patch.object(notes, "Anthropic") as A:
        client = notes._get_anthropic_client()
        A.assert_called_once_with(api_key="key-x")
        client.messages.create(model="m", max_tokens=1, system="router", messages=[])
        assert A.return_value.messages.create.call_args.kwargs["system"] == "router"


@pytest.mark.parametrize("env_name", ["ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_API_KEY"])
def test_haiku_55_drops_temperature_and_disables_thinking(monkeypatch, env_name):
    monkeypatch.delenv("ANTHROPIC_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv(env_name, "x")
    with mock.patch.object(notes, "Anthropic") as A:
        client = notes._get_anthropic_client()
        create = A.return_value.messages.create
        client.messages.create(model="claude-haiku-5-5", max_tokens=1, temperature=0, messages=[])
        assert "temperature" not in create.call_args.kwargs
        assert create.call_args.kwargs["thinking"] == {"type": "disabled"}
        client.messages.create(model="claude-haiku-4-5", max_tokens=1, temperature=0, messages=[])
        assert create.call_args.kwargs["temperature"] == 0
        assert "thinking" not in create.call_args.kwargs


class _Status(Exception):
    def __init__(self, status_code):
        self.status_code = status_code


def _two_tokens(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN", "one")
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN_2", "two")
    inners = [mock.MagicMock(), mock.MagicMock()]
    with mock.patch.object(notes, "Anthropic", side_effect=inners):
        client = notes._get_anthropic_client()
    return client, inners[0].messages.create, inners[1].messages.create


@pytest.mark.parametrize("status", [401, 403, 429])
def test_failover_to_second_token_and_stays_there(monkeypatch, status):
    client, first, second = _two_tokens(monkeypatch)
    first.side_effect = _Status(status)
    second.return_value = "ok"
    for _ in range(2):
        assert client.messages.create(model="m", system="router", messages=[]) == "ok"
    assert first.call_count == 1 and second.call_count == 2
    # блок идентичности добавлен один раз и после переключения
    assert len(second.call_args_list[0].kwargs["system"]) == 2


@pytest.mark.parametrize("status,second_calls", [(400, 0), (429, 1)])
def test_failover_raises_when_not_retriable_or_all_exhausted(monkeypatch, status, second_calls):
    client, first, second = _two_tokens(monkeypatch)
    first.side_effect = second.side_effect = _Status(status)
    with pytest.raises(_Status):
        client.messages.create(model="m", messages=[])
    assert second.call_count == second_calls


def test_nothing_configured(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with mock.patch.object(notes, "Anthropic"):
        assert notes._get_anthropic_client() is None

"""Answers fail over to a backup model when the main one is overloaded."""
import anthropic
import httpx2
import pytest

from scrollback import bedrock
from scrollback.bot import user
from scrollback.config import CLAUDE_MODEL_ID
from scrollback.query import synthesis
from tests.fakes import FakeClaude, response, text_block, tool_use

G, BACKUP = 5, "anthropic.backup-model"


def _overloaded():
    return anthropic.OverloadedError(
        "Overloaded", response=httpx2.Response(529, request=httpx2.Request("POST", "https://bedrock")), body=None)


@pytest.fixture(autouse=True)
def _setup(monkeypatch, pool_db):
    monkeypatch.setattr(synthesis, "FAILOVER_MODEL_ID", BACKUP)
    monkeypatch.setattr(synthesis, "_primary_rest_until", 0.0)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])


def _claude(monkeypatch, *responses):
    claude = FakeClaude(*responses)
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    return claude


def test_an_overloaded_call_is_retried_on_the_backup_model_for_the_rest_of_the_answer(monkeypatch):
    claude = _claude(monkeypatch, response([tool_use("beach")], stop_reason="tool_use"),
                     _overloaded(), response([text_block("Alex went.")]))
    a = synthesis.answer(G, "who went?")
    assert a.text == "Alex went." and a.model == BACKUP
    assert [c["model"] for c in claude.calls] == [CLAUDE_MODEL_ID, CLAUDE_MODEL_ID, BACKUP]
    assert claude.calls[2]["messages"] == claude.calls[1]["messages"]       # same request, other model
    assert user._footer(a).endswith("backup model")

    # new questions start on the backup model during the cooldown, then go back
    claude = _claude(monkeypatch, response([text_block("Sam.")]))
    assert synthesis.answer(G, "who else?").model == BACKUP and claude.calls[0]["model"] == BACKUP
    monkeypatch.setattr(synthesis, "_primary_rest_until", 0.0)
    claude = _claude(monkeypatch, response([text_block("Sam.")]))
    a = synthesis.answer(G, "who else?")
    assert a.model == CLAUDE_MODEL_ID and "backup" not in user._footer(a)


def test_without_a_backup_model_the_error_reaches_the_caller(monkeypatch):
    monkeypatch.setattr(synthesis, "FAILOVER_MODEL_ID", "")
    _claude(monkeypatch, _overloaded())
    with pytest.raises(anthropic.OverloadedError):
        synthesis.answer(G, "who went?")
    assert not synthesis._primary_resting()


def test_other_errors_do_not_fail_over(monkeypatch):
    bad = anthropic.BadRequestError(
        "bad", response=httpx2.Response(400, request=httpx2.Request("POST", "https://bedrock")), body=None)
    claude = _claude(monkeypatch, bad)
    with pytest.raises(anthropic.BadRequestError):
        synthesis.answer(G, "who went?")
    assert len(claude.calls) == 1 and not synthesis._primary_resting()

"""Server-side advisory tool output and agent-facing argument contract."""

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from omnigent.zof import ask_zof as tool
from omnigent.zof.copilot_client import ADVISORY_NOTICE, ZofCopilotError


@pytest.mark.asyncio
async def test_advisory_uses_bound_identity_and_only_supplied_text(monkeypatch):
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "example-tenant")
    sync = AsyncMock(return_value="Looks fine")
    monkeypatch.setattr(tool, "chat_sync", sync)
    result = await tool.ask_zof(
        "Please review", "example diff", ["a.txt"], session_id="chat", actor_id="editor"
    )
    assert result == f"Looks fine\n\n{ADVISORY_NOTICE}"
    assert sync.await_args.kwargs == {
        "conversation_id": "neutral:chat",
        "actor_id": "editor",
        "message": "Please review\n\n--- diff ---\nexample diff\n\n--- files ---\na.txt",
        "context": {"source": "zof-neutral", "via": "ask_zof"},
    }
    await tool.ask_zof("review", "x" * 20_000, session_id="chat", actor_id="editor")
    message = sync.await_args.kwargs["message"]
    assert len(message) <= 8000 and message.endswith("to fit Zof's limit.]")

    sync.side_effect = ZofCopilotError("unauthorized")
    assert await tool.ask_zof("review", session_id="chat", actor_id="editor") == (
        "Zof couldn't sign in to the Zof service. An admin needs to check the Zof service token."
    )
    monkeypatch.delenv("ZOF_COPILOT_URL")
    sync.reset_mock()
    assert await tool.ask_zof("review", session_id="chat", actor_id="editor") == (
        "Zof isn't set up on this server yet."
    )
    sync.assert_not_awaited()


def test_model_schema_describes_the_review_boundary_and_excludes_routing_fields():
    schema = tool.ask_zof_schema()
    assert schema["name"] == "ask_zof"
    description = schema["description"].lower()
    assert "git diff" in description and "do not call" in description
    assert "@zof, check this" in description
    assert set(schema["parameters"]["properties"]) == {"request", "diff", "files"}
    with pytest.raises(ValidationError):
        tool.AskZofArguments.model_validate({"request": "Review", "actor_id": "other"})

"""Turn lifecycle hooks — CCM must not truncate on summarizer failure for ordering."""

from __future__ import annotations

import pytest

from src.services.conversation_context_manager import (
    ConversationSession,
    context_manager,
)


@pytest.mark.asyncio
async def test_ccm_summary_failure_preserves_unsummarized_messages(monkeypatch):
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_ENABLE_SUMMARIZATION", True
    )
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_SUMMARY_THRESHOLD", 2
    )
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_MAX_MESSAGES", 2
    )

    session = ConversationSession(
        session_key="ccm:whatsapp:tenant:254700000001",
        platform="whatsapp",
        owner_user_id="tenant",
        sender_id="254700000001",
        metadata={"order_type": "food"},
    )
    for i in range(6):
        session.messages.append(
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"}
        )

    async def _fail_summary(_session):
        raise RuntimeError("summarizer unavailable")

    monkeypatch.setattr(context_manager, "_summarize_old_messages", _fail_summary)

    await context_manager.add_message(session, "user", "fresh inbound")

    assert len(session.messages) >= 6
    assert session.messages[-1]["content"] == "fresh inbound"
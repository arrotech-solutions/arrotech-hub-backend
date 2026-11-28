"""Layer C — append-only episodic event store."""

import pytest

from src.services.commerce_episodic_store import EpisodicEvent, append_episode, list_episodes


def _inbound(tenant_id, conversation_id: str, wamid: str, text: str) -> EpisodicEvent:
    return EpisodicEvent(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        event_type="inbound",
        provider_message_id=wamid,
        text=text,
        payload=None,
        sequence=0,
    )


@pytest.mark.asyncio
async def test_append_and_list_episodes(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254712345678"
    e1 = await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.AAA", "Hello")
    )
    e2 = await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.BBB", "large please")
    )
    await db_session.commit()

    assert e1.sequence == 1
    assert e2.sequence == 2

    page = await list_episodes(db_session, conversation_id=conv, after_seq=None, limit=10)
    assert [ev.provider_message_id for ev in page] == ["wamid.AAA", "wamid.BBB"]


@pytest.mark.asyncio
async def test_duplicate_wamid_append_is_noop(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000002"
    event = _inbound(test_user.id, conv, "wamid.DUP1", "same")

    first = await append_episode(db_session, event)
    again = await append_episode(db_session, event)
    await db_session.commit()

    assert first.id == again.id
    assert first.sequence == again.sequence == 1

    page = await list_episodes(db_session, conversation_id=conv, after_seq=None, limit=10)
    assert len(page) == 1


@pytest.mark.asyncio
async def test_same_text_different_wamids_both_stored(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000003"
    text = "large"

    await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.X1", text)
    )
    await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.X2", text)
    )
    await db_session.commit()

    page = await list_episodes(db_session, conversation_id=conv, after_seq=None, limit=10)
    assert len(page) == 2
    assert page[0].text == page[1].text == text
    assert page[0].provider_message_id != page[1].provider_message_id


@pytest.mark.asyncio
async def test_list_episodes_after_seq(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000004"
    for i, wamid in enumerate(["wamid.S1", "wamid.S2", "wamid.S3"], start=1):
        await append_episode(
            db_session,
            _inbound(test_user.id, conv, wamid, f"msg{i}"),
        )
    await db_session.commit()

    tail = await list_episodes(db_session, conversation_id=conv, after_seq=1, limit=10)
    assert [e.sequence for e in tail] == [2, 3]
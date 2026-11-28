"""Layer C — append-only episodic event store."""

from unittest.mock import AsyncMock, patch

import pytest

from src.services import commerce_episodic_store as episodic_mod
from src.services.commerce_episodic_store import EpisodicEvent, append_episode, list_episodes


def _inbound(
    tenant_id,
    conversation_id: str,
    wamid: str,
    text: str,
    *,
    turn_id: str = "turn-1",
) -> EpisodicEvent:
    return EpisodicEvent(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        event_type="inbound",
        provider_message_id=wamid,
        text=text,
        payload=None,
        sequence=0,
        turn_id=turn_id,
        sender="254712345678",
        phone_number_id="100200300",
    )


@pytest.mark.asyncio
async def test_append_and_list_episodes(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254712345678"
    e1 = await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.AAA", "Hello", turn_id="t1")
    )
    e2 = await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.BBB", "large please", turn_id="t2")
    )
    await db_session.commit()

    assert e1.sequence == 1
    assert e2.sequence == 2
    assert e1.turn_id == "t1"
    assert e1.sender == "254712345678"
    assert e1.phone_number_id == "100200300"
    assert e1.created_at is not None

    page = await list_episodes(
        db_session, tenant_id=test_user.id, conversation_id=conv, after_seq=None, limit=10
    )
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

    page = await list_episodes(
        db_session, tenant_id=test_user.id, conversation_id=conv, after_seq=None, limit=10
    )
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

    page = await list_episodes(
        db_session, tenant_id=test_user.id, conversation_id=conv, after_seq=None, limit=10
    )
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

    tail = await list_episodes(
        db_session, tenant_id=test_user.id, conversation_id=conv, after_seq=1, limit=10
    )
    assert [e.sequence for e in tail] == [2, 3]


@pytest.mark.asyncio
async def test_list_episodes_tenant_scoped_empty_for_other_tenant(
    db_session, test_user, test_user_2
):
    conv = "ccm:whatsapp:shared:254712345678"
    await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.TEN1", "tenant one")
    )
    await db_session.commit()

    own = await list_episodes(
        db_session, tenant_id=test_user.id, conversation_id=conv, after_seq=None, limit=10
    )
    cross = await list_episodes(
        db_session, tenant_id=test_user_2.id, conversation_id=conv, after_seq=None, limit=10
    )
    assert len(own) == 1
    assert cross == []


@pytest.mark.asyncio
async def test_sequence_conflict_retries_allocation(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000005"
    real_next = episodic_mod._next_sequence
    planned = iter([1, 1])

    async def flaky_next(db, tenant_id, conversation_id):
        try:
            return next(planned)
        except StopIteration:
            return await real_next(db, tenant_id, conversation_id)

    await append_episode(
        db_session, _inbound(test_user.id, conv, "wamid.RACE1", "first")
    )
    with patch.object(episodic_mod, "_next_sequence", new=AsyncMock(side_effect=flaky_next)):
        second = await append_episode(
            db_session, _inbound(test_user.id, conv, "wamid.RACE2", "second")
        )
    assert second.sequence == 2
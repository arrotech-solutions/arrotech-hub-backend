"""Layer C — append-only episodic events keyed by conversation sequence + wamid."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CommerceEpisodicEvent

_MAX_SEQUENCE_RETRIES = 5


class EpisodicEvent(BaseModel):
    """One durable turn fragment for context assembly (not commerce truth)."""

    model_config = ConfigDict(extra="allow")

    id: uuid.UUID | None = None
    tenant_id: uuid.UUID
    conversation_id: str
    sequence: int = Field(default=0, ge=0)
    event_type: str
    provider_message_id: str | None = None
    text: str | None = None
    payload: dict | None = None
    turn_id: str | None = None
    sender: str | None = None
    phone_number_id: str | None = None
    created_at: datetime | None = None

    @field_validator("tenant_id", mode="before")
    @classmethod
    def _coerce_tenant(cls, value):
        if isinstance(value, uuid.UUID):
            return value
        return uuid.UUID(str(value))


def _as_uuid(value) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _row_to_event(row: CommerceEpisodicEvent) -> EpisodicEvent:
    return EpisodicEvent(
        id=row.id,
        tenant_id=row.user_id,
        conversation_id=row.conversation_id,
        sequence=int(row.sequence),
        event_type=row.event_type,
        provider_message_id=row.provider_message_id,
        text=row.text,
        payload=row.payload,
        turn_id=row.turn_id,
        sender=row.sender,
        phone_number_id=row.phone_number_id,
        created_at=row.created_at,
    )


async def _next_sequence(
    db: AsyncSession, tenant_id: uuid.UUID, conversation_id: str
) -> int:
    stmt = select(func.coalesce(func.max(CommerceEpisodicEvent.sequence), 0)).where(
        CommerceEpisodicEvent.user_id == tenant_id,
        CommerceEpisodicEvent.conversation_id == conversation_id,
    )
    result = await db.execute(stmt)
    current = int(result.scalar_one() or 0)
    return current + 1


async def _load_by_wamid(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    provider_message_id: str,
) -> EpisodicEvent | None:
    stmt = select(CommerceEpisodicEvent).where(
        CommerceEpisodicEvent.user_id == tenant_id,
        CommerceEpisodicEvent.provider_message_id == provider_message_id,
    )
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()
    if row is None:
        return None
    return _row_to_event(row)


async def append_episode(db: AsyncSession, event: EpisodicEvent) -> EpisodicEvent:
    tenant_id = _as_uuid(event.tenant_id)

    if event.event_type == "inbound" and event.provider_message_id:
        existing = await _load_by_wamid(db, tenant_id, event.provider_message_id)
        if existing is not None:
            return existing

    for _attempt in range(_MAX_SEQUENCE_RETRIES):
        sequence = await _next_sequence(db, tenant_id, event.conversation_id)
        row = CommerceEpisodicEvent(
            user_id=tenant_id,
            conversation_id=event.conversation_id,
            sequence=sequence,
            event_type=event.event_type,
            provider_message_id=event.provider_message_id,
            text=event.text,
            payload=event.payload,
            turn_id=event.turn_id,
            sender=event.sender,
            phone_number_id=event.phone_number_id,
        )
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
            return _row_to_event(row)
        except IntegrityError:
            if event.provider_message_id:
                dup = await _load_by_wamid(db, tenant_id, event.provider_message_id)
                if dup is not None:
                    return dup
            continue

    raise RuntimeError("failed to allocate episodic sequence after retries")


async def list_episodes_recent(
    db: AsyncSession,
    *,
    tenant_id,
    conversation_id: str,
    limit: int = 200,
) -> list[EpisodicEvent]:
    """Return the newest ``limit`` episodes in chronological order (for context assembly)."""
    uid = _as_uuid(tenant_id)
    stmt = (
        select(CommerceEpisodicEvent)
        .where(
            CommerceEpisodicEvent.user_id == uid,
            CommerceEpisodicEvent.conversation_id == conversation_id,
        )
        .order_by(CommerceEpisodicEvent.sequence.desc())
        .limit(max(1, limit))
    )
    result = await db.execute(stmt)
    rows = list(reversed(result.scalars().all()))
    return [_row_to_event(row) for row in rows]


async def list_episodes(
    db: AsyncSession,
    *,
    tenant_id,
    conversation_id: str,
    after_seq: int | None,
    limit: int,
) -> list[EpisodicEvent]:
    uid = _as_uuid(tenant_id)
    stmt = (
        select(CommerceEpisodicEvent)
        .where(
            CommerceEpisodicEvent.user_id == uid,
            CommerceEpisodicEvent.conversation_id == conversation_id,
        )
        .order_by(CommerceEpisodicEvent.sequence.asc())
        .limit(max(1, limit))
    )
    if after_seq is not None:
        stmt = stmt.where(CommerceEpisodicEvent.sequence > after_seq)
    result = await db.execute(stmt)
    rows = result.scalars().all()
    return [_row_to_event(row) for row in rows]
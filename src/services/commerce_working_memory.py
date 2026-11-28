"""Layer B — schema-versioned working memory snapshots (not commerce truth)."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CommerceWorkingMemorySnapshot


class WorkingMemoryStaleError(RuntimeError):
    """Raised when optimistic sequence does not match the stored row."""


class WorkingMemorySnapshot(BaseModel):
    """Structured assistant working memory for a single messaging conversation."""

    tenant_id: uuid.UUID
    conversation_id: str
    sequence: int = Field(ge=0, description="0 before first persist; bumps on each save")
    schema_version: int = Field(default=1, ge=1)
    active_intent: str | None = None
    pending_question: str | None = None
    constraints: dict[str, Any] = Field(default_factory=dict)
    selected_options: list[Any] = Field(default_factory=list)
    rejected_options: list[Any] = Field(default_factory=list)
    last_presented_choices: list[Any] = Field(default_factory=list)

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


def _row_to_snapshot(row: CommerceWorkingMemorySnapshot) -> WorkingMemorySnapshot:
    payload = dict(row.snapshot or {})
    payload.setdefault("schema_version", 1)
    return WorkingMemorySnapshot(
        tenant_id=row.user_id,
        conversation_id=row.conversation_id,
        sequence=int(row.sequence),
        schema_version=int(payload.get("schema_version", 1)),
        active_intent=payload.get("active_intent"),
        pending_question=payload.get("pending_question"),
        constraints=payload.get("constraints") or {},
        selected_options=payload.get("selected_options") or [],
        rejected_options=payload.get("rejected_options") or [],
        last_presented_choices=payload.get("last_presented_choices") or [],
    )


def _snapshot_payload(snapshot: WorkingMemorySnapshot) -> dict[str, Any]:
    return {
        "schema_version": snapshot.schema_version,
        "active_intent": snapshot.active_intent,
        "pending_question": snapshot.pending_question,
        "constraints": snapshot.constraints,
        "selected_options": snapshot.selected_options,
        "rejected_options": snapshot.rejected_options,
        "last_presented_choices": snapshot.last_presented_choices,
    }


async def load_working_memory(
    db: AsyncSession,
    *,
    tenant_id,
    conversation_id: str,
) -> WorkingMemorySnapshot | None:
    uid = _as_uuid(tenant_id)
    stmt = select(CommerceWorkingMemorySnapshot).where(
        CommerceWorkingMemorySnapshot.user_id == uid,
        CommerceWorkingMemorySnapshot.conversation_id == conversation_id,
    )
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()
    if row is None:
        return None
    return _row_to_snapshot(row)


async def save_working_memory(db: AsyncSession, snapshot: WorkingMemorySnapshot) -> None:
    uid = _as_uuid(snapshot.tenant_id)
    payload = _snapshot_payload(snapshot)

    stmt = select(CommerceWorkingMemorySnapshot).where(
        CommerceWorkingMemorySnapshot.user_id == uid,
        CommerceWorkingMemorySnapshot.conversation_id == snapshot.conversation_id,
    )
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()

    if row is None:
        if snapshot.sequence != 0:
            raise WorkingMemoryStaleError(
                "no working memory row; expected sequence 0 for create"
            )
        row = CommerceWorkingMemorySnapshot(
            user_id=uid,
            conversation_id=snapshot.conversation_id,
            sequence=1,
            snapshot=payload,
        )
        db.add(row)
        await db.flush()
        return

    if int(row.sequence) != int(snapshot.sequence):
        raise WorkingMemoryStaleError(
            f"stale working memory: have {row.sequence}, got {snapshot.sequence}"
        )

    next_seq = int(row.sequence) + 1
    updated = await db.execute(
        update(CommerceWorkingMemorySnapshot)
        .where(
            CommerceWorkingMemorySnapshot.user_id == uid,
            CommerceWorkingMemorySnapshot.conversation_id == snapshot.conversation_id,
            CommerceWorkingMemorySnapshot.sequence == snapshot.sequence,
        )
        .values(sequence=next_seq, snapshot=payload)
    )
    if updated.rowcount != 1:
        raise WorkingMemoryStaleError("concurrent working memory update lost race")
    await db.flush()
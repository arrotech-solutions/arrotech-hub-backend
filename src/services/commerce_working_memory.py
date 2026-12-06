"""Layer B — schema-versioned working memory snapshots (not commerce truth)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CommerceWorkingMemorySnapshot

_IDENTITY_FIELDS = frozenset({"tenant_id", "conversation_id", "sequence"})


class WorkingMemoryStaleError(RuntimeError):
    """Raised when optimistic sequence does not match the stored row."""


class FactProvenance(BaseModel):
    """Where a working-memory fact came from (never chain-of-thought)."""

    source: str | None = None
    scope: str | None = None
    explicit: bool = False


class PresentedChoice(BaseModel):
    id: str
    label: str


class PendingQuestion(BaseModel):
    field: str
    options: list[str] = Field(default_factory=list)
    asked_at: str | None = None
    expected_answer: str | None = None


class WorkingMemorySnapshot(BaseModel):
    """Structured assistant working memory for a single messaging conversation (V2 §4.5.2)."""

    model_config = ConfigDict(extra="allow")

    tenant_id: uuid.UUID
    conversation_id: str
    sequence: int = Field(ge=0, description="0 before first persist; bumps on each save")
    schema_version: int = Field(default=1, ge=1)
    active_task: str | None = None
    task_stage: str | None = None
    active_intent: str | None = None
    entities: dict[str, Any] = Field(default_factory=dict)
    explicit_preferences: dict[str, Any] = Field(default_factory=dict)
    known_fields: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    unresolved_ambiguities: list[Any] = Field(default_factory=list)
    corrections: list[Any] = Field(default_factory=list)
    last_customer_message_id: str | None = None
    last_processed_sequence: int | None = None
    last_assistant_message_id: str | None = None
    last_updated_at: str | None = None
    pending_question: PendingQuestion | None = None
    constraints: dict[str, Any] = Field(default_factory=dict)
    selected_options: list[Any] = Field(default_factory=list)
    rejected_options: list[Any] = Field(default_factory=list)
    last_presented_choices: list[PresentedChoice] = Field(default_factory=list)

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


def _snapshot_payload(snapshot: WorkingMemorySnapshot) -> dict[str, Any]:
    return snapshot.model_dump(
        mode="json",
        exclude=_IDENTITY_FIELDS,
        exclude_none=False,
    )


def _row_to_snapshot(row: CommerceWorkingMemorySnapshot) -> WorkingMemorySnapshot:
    payload = dict(row.snapshot or {})
    payload.setdefault("schema_version", 1)
    return WorkingMemorySnapshot.model_validate(
        {
            "tenant_id": row.user_id,
            "conversation_id": row.conversation_id,
            "sequence": int(row.sequence),
            **payload,
        }
    )


def _with_saved_sequence(
    snapshot: WorkingMemorySnapshot, sequence: int
) -> WorkingMemorySnapshot:
    saved = snapshot.model_copy(deep=True)
    saved.sequence = sequence
    now = datetime.now(timezone.utc).isoformat()
    saved.last_updated_at = now
    return saved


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


async def save_working_memory(
    db: AsyncSession, snapshot: WorkingMemorySnapshot
) -> WorkingMemorySnapshot:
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
        insert_row = CommerceWorkingMemorySnapshot(
            user_id=uid,
            conversation_id=snapshot.conversation_id,
            sequence=1,
            snapshot=payload,
            updated_at=func.now(),
        )
        try:
            async with db.begin_nested():
                db.add(insert_row)
                await db.flush()
        except IntegrityError:
            existing = await load_working_memory(
                db, tenant_id=uid, conversation_id=snapshot.conversation_id
            )
            if existing is not None:
                raise WorkingMemoryStaleError(
                    "concurrent working memory create lost race"
                ) from None
            raise
        return _with_saved_sequence(snapshot, 1)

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
        .values(sequence=next_seq, snapshot=payload, updated_at=func.now())
    )
    if updated.rowcount != 1:
        raise WorkingMemoryStaleError("concurrent working memory update lost race")
    await db.flush()
    return _with_saved_sequence(snapshot, next_seq)
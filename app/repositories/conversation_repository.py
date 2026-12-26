from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.models.orm import Conversation


def save_conversation(session: Session, conversation: dict) -> Conversation:
    row = Conversation(**conversation)
    session.add(row)
    session.flush()
    return row


def fetch_conversation(session: Session, conversation_id: UUID) -> Conversation:
    conversation = session.get(Conversation, conversation_id)
    if conversation is None:
        raise KeyError(conversation_id)
    return conversation


def modify_turn_lease(session: Session, conversation_id: UUID, lease: timedelta) -> datetime | None:
    """Takes the Turn lease if it's free or expired; returns its start, or None if it's held."""
    return session.scalars(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            or_(
                Conversation.turn_started_at.is_(None),
                Conversation.turn_started_at < func.now() - lease,
            ),
        )
        .values(turn_started_at=func.now())
        .returning(Conversation.turn_started_at)
    ).one_or_none()


def fetch_turn_lease(session: Session, conversation_id: UUID, turn_started_at: datetime) -> bool:
    """Whether the lease is still the caller's. Locks the row, so it stays so until commit."""
    statement = (
        select(Conversation.conversation_id)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.turn_started_at == turn_started_at,
        )
        .with_for_update()
    )
    return session.scalars(statement).one_or_none() is not None


def remove_turn_lease(session: Session, conversation_id: UUID, turn_started_at: datetime) -> bool:
    """Releases the lease; False if it's no longer the caller's."""
    released = session.scalars(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.turn_started_at == turn_started_at,
        )
        .values(turn_started_at=None)
        .returning(Conversation.conversation_id)
    ).one_or_none()
    return released is not None

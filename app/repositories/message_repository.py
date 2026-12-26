from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.models.orm import Message


def save_message(session: Session, message: dict) -> Message:
    row = Message(**message)
    session.add(row)
    session.flush()
    return row


def fetch_messages(
    session: Session, conversation_id: UUID, after: UUID | None, limit: int
) -> list[Message]:
    """Oldest first, starting after the given Message; KeyError if it isn't in the Conversation."""
    statement = select(Message).where(Message.conversation_id == conversation_id)
    if after is not None:
        cursor = session.scalars(statement.where(Message.message_id == after)).one_or_none()
        if cursor is None:
            raise KeyError(after)
        # Compared as a pair, so Messages with the same created_at are never skipped or repeated.
        statement = statement.where(
            tuple_(Message.created_at, Message.message_id) > (cursor.created_at, cursor.message_id)
        )
    statement = statement.order_by(Message.created_at, Message.message_id).limit(limit)
    return list(session.scalars(statement).all())


def fetch_latest_messages(session: Session, conversation_id: UUID, limit: int) -> list[Message]:
    """The last `limit` Messages, oldest first."""
    statement = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.message_id.desc())
        .limit(limit)
    )
    return list(reversed(session.scalars(statement).all()))


def fetch_event_reply(session: Session, event_id: UUID) -> Message | None:
    """The Intake Agent's reply to an outbox event; None if the event hasn't been answered."""
    return session.scalars(select(Message).where(Message.outbox_event_id == event_id)).one_or_none()

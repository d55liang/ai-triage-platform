from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.models.enums import MessageAuthor
from app.models.orm import Conversation, Message, Ticket
from app.repositories.conversation_repository import (
    fetch_conversation,
    fetch_turn_lease,
    modify_turn_lease,
    remove_turn_lease,
    save_conversation,
)
from app.repositories.message_repository import fetch_messages, save_message
from app.repositories.ticket_repository import fetch_tickets_by_conversation

# Longer than a whole Turn: at most five model calls of about 20 s each. A crashed Turn's lease
# frees itself after this long.
TURN_LEASE = timedelta(minutes=2)


class TurnLostError(Exception):
    """The Turn's lease expired and may belong to a newer Turn, so this one must stop.

    Not a ValueError: a tool's ValueError goes back to the model, but this ends the Turn.
    """


class TurnInProgressError(ValueError):
    """Another Turn holds the Conversation's lease.

    Its own class, so the intake worker can wait for the lease without also catching the ValueErrors
    a failed Turn raises.
    """


def create_conversation(session: Session, user_id: str) -> Conversation:
    return save_conversation(session, {"conversation_id": uuid4(), "user_id": user_id})


def get_conversation(session: Session, conversation_id: UUID) -> tuple[Conversation, list[Ticket]]:
    conversation = fetch_conversation(session, conversation_id)
    return conversation, fetch_tickets_by_conversation(session, conversation_id)


def get_messages(
    session: Session, conversation_id: UUID, after: UUID | None, limit: int
) -> list[Message]:
    # Raises KeyError for an unknown Conversation, which would otherwise look like an empty one.
    fetch_conversation(session, conversation_id)
    return fetch_messages(session, conversation_id, after, limit)


def _save_message(
    session: Session,
    conversation_id: UUID,
    author: MessageAuthor,
    content: str,
    outbox_event_id: UUID | None = None,
) -> Message:
    message = {
        "message_id": uuid4(),
        "conversation_id": conversation_id,
        "author": author,
        "content": content,
        "outbox_event_id": outbox_event_id,
    }
    return save_message(session, message)


def start_turn(session: Session, conversation_id: UUID) -> datetime:
    """Takes the Turn lease; returns its fencing token.

    Raises KeyError for an unknown Conversation, and TurnInProgressError if the lease is held.
    """
    turn_started_at = modify_turn_lease(session, conversation_id, TURN_LEASE)
    if turn_started_at is None:
        # No row matched: past this fetch the Conversation exists, so the lease is the problem.
        fetch_conversation(session, conversation_id)
        raise TurnInProgressError(conversation_id)
    return turn_started_at


def start_user_turn(session: Session, conversation_id: UUID, content: str) -> datetime:
    """Takes the Turn lease and saves the User's Message, which a held lease leaves unsaved."""
    turn_started_at = start_turn(session, conversation_id)
    _save_message(session, conversation_id, MessageAuthor.USER, content)
    return turn_started_at


def check_turn(session: Session, conversation_id: UUID, turn_started_at: datetime) -> None:
    """Raises TurnLostError unless the lease is still held, and holds it until commit."""
    if not fetch_turn_lease(session, conversation_id, turn_started_at):
        raise TurnLostError(conversation_id)


def release_turn(session: Session, conversation_id: UUID, turn_started_at: datetime) -> None:
    """Ends a Turn without a reply. Does nothing if the lease is no longer this Turn's."""
    remove_turn_lease(session, conversation_id, turn_started_at)


def finish_turn(
    session: Session,
    conversation_id: UUID,
    turn_started_at: datetime,
    reply: str,
    outbox_event_id: UUID | None = None,
) -> Message:
    """Saves the Intake Agent's reply and releases the lease, or raises TurnLostError.

    outbox_event_id is the event an agent-initiated Turn answers; it's unique across Messages.
    """
    if not remove_turn_lease(session, conversation_id, turn_started_at):
        raise TurnLostError(conversation_id)
    return _save_message(
        session, conversation_id, MessageAuthor.INTAKE_AGENT, reply, outbox_event_id
    )

from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.models.orm import Conversation, Message, Ticket
from app.repositories.conversation_repository import fetch_conversation, save_conversation
from app.repositories.message_repository import fetch_messages
from app.repositories.ticket_repository import fetch_tickets_by_conversation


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

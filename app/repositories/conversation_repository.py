from uuid import UUID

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

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from app.dependencies import SessionDep
from app.models.orm import Conversation, Message
from app.models.request import CreateConversationRequest
from app.models.response import (
    ConversationItem,
    ConversationWithTicketsItem,
    MessagesResponse,
    TicketItem,
)
from app.services.conversation_service import create_conversation, get_conversation, get_messages

conversation_router = APIRouter(prefix="/conversations", tags=["conversations"])


@conversation_router.post("", response_model=ConversationItem, status_code=201)
def create_conversation_api(
    request: CreateConversationRequest, session: SessionDep
) -> Conversation:
    return create_conversation(session, user_id=request.user_id)


@conversation_router.get(
    "/{conversation_id}", response_model=ConversationWithTicketsItem, status_code=200
)
def get_conversation_api(conversation_id: UUID, session: SessionDep) -> ConversationWithTicketsItem:
    try:
        conversation, tickets = get_conversation(session, conversation_id)
    except KeyError as e:
        raise HTTPException(
            status_code=404, detail=f"Conversation {conversation_id} not found."
        ) from e
    return ConversationWithTicketsItem(
        conversation_id=conversation.conversation_id,
        user_id=conversation.user_id,
        created_at=conversation.created_at,
        tickets=[TicketItem.model_validate(ticket) for ticket in tickets],
    )


@conversation_router.get(
    "/{conversation_id}/messages", response_model=MessagesResponse, status_code=200
)
def get_messages_api(
    conversation_id: UUID,
    session: SessionDep,
    after: Annotated[
        UUID | None, Query(description="Return only Messages after this one; omit to start over")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum messages to return")] = 50,
) -> dict[str, list[Message]]:
    try:
        return {"data": get_messages(session, conversation_id, after, limit)}
    except KeyError as e:
        # Either the Conversation, or the `after` Message within it.
        raise HTTPException(
            status_code=404, detail=f"Conversation or message {e.args[0]} not found."
        ) from e

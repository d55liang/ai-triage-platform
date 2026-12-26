from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from app.dependencies import AnthropicDep, SessionDep, TransactionDep
from app.models.orm import Conversation, Message
from app.models.request import CreateConversationRequest, CreateMessageRequest
from app.models.response import (
    ConversationItem,
    ConversationWithTicketsItem,
    MessageItem,
    MessagesResponse,
    TicketItem,
)
from app.services.conversation_service import (
    TurnLostError,
    create_conversation,
    get_conversation,
    get_messages,
)
from app.services.intake_service import run_user_turn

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


@conversation_router.post(
    "/{conversation_id}/messages", response_model=MessageItem, status_code=201
)
def create_message_api(
    conversation_id: UUID,
    request: CreateMessageRequest,
    transaction: TransactionDep,
    client: AnthropicDep,
) -> Message:
    """Runs a Turn and returns the Intake Agent's reply, not the User's Message."""
    # No SessionDep: it would hold one transaction open through every model call.
    try:
        return run_user_turn(client, transaction, conversation_id, request.content)
    except KeyError as e:
        raise HTTPException(
            status_code=404, detail=f"Conversation {conversation_id} not found."
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=409,
            detail=f"Conversation {conversation_id} already has a turn in progress.",
        ) from e
    except TurnLostError as e:
        raise HTTPException(
            status_code=409,
            detail=f"The turn in conversation {conversation_id} took too long and was replaced.",
        ) from e

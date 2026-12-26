from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import OutboxEventType


class TicketPayload(BaseModel):
    ticket_id: Annotated[UUID, Field(description="ID of the Ticket the event is about")]


class TicketQueuedMessage(BaseModel):
    """The envelope the relay sends for a ticket.queued event, validated as the worker receives it.

    Any other event type fails validation, so a message on the wrong queue ends in the DLQ.
    """

    event_id: Annotated[UUID, Field(description="ID of the outbox event the message came from")]
    event_type: Annotated[
        Literal[OutboxEventType.TICKET_QUEUED], Field(description="Always ticket.queued")
    ]
    payload: Annotated[TicketPayload, Field(description="The event's data: only IDs")]


class FinishedTicketPayload(TicketPayload):
    # Names the attempt the event is about, since a Ticket can become UNMATCHED more than once.
    triage_attempts: Annotated[
        int, Field(ge=0, description="The Ticket's triage_attempts when the event was written")
    ]


class IntakeEventMessage(BaseModel):
    """The envelope for an event that starts an agent-initiated Turn: Triage finished a Ticket."""

    event_id: Annotated[UUID, Field(description="ID of the outbox event the message came from")]
    event_type: Annotated[
        Literal[
            OutboxEventType.TICKET_TRIAGED,
            OutboxEventType.TICKET_UNMATCHED,
            OutboxEventType.TICKET_FAILED,
        ],
        Field(description="How Triage finished"),
    ]
    payload: Annotated[FinishedTicketPayload, Field(description="Which Ticket, and which attempt")]

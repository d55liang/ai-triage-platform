"""The Intake Agent's Turn: a bounded tool-calling loop (DESIGN.md §12, §19)."""

import logging
from datetime import datetime
from uuid import UUID

from anthropic import Anthropic
from anthropic.types import Message as ModelResponse
from sqlalchemy.orm import Session

from app.database import Transaction
from app.models.enums import OutboxEventType, TicketStatus
from app.models.orm import Message, Ticket
from app.models.queue import IntakeEventMessage
from app.repositories.message_repository import fetch_event_reply, fetch_latest_messages
from app.repositories.ticket_repository import fetch_tickets_by_conversation
from app.services.conversation_service import (
    TurnLostError,
    finish_turn,
    release_turn,
    start_turn,
    start_user_turn,
)
from app.services.intake_prompt import build_messages, build_system
from app.services.intake_tools import (
    EVENT_TURN_TOOLS,
    USER_TURN_TOOLS,
    build_tools,
    run_tool,
)
from app.services.ticket_service import get_ticket
from app.services.triage_service import explain_unmatched
from app.services.workflow_run_service import get_missing_inputs, get_workflow_run_for_ticket

MODEL = "claude-sonnet-5-6"
# Thinking is always on for this model, and its tokens count against the limit.
MAX_TOKENS = 4096
# Bounds a Turn's cost and time: five calls of about 20 s fit in the 2-minute lease.
MAX_MODEL_CALLS = 5
MESSAGE_WINDOW = 20
FAILURE_REPLY = "Sorry, something went wrong on my side. Please try again."
# The status each event announces. A Ticket that no longer has it has moved on.
EVENT_STATUSES = {
    OutboxEventType.TICKET_TRIAGED: TicketStatus.TRIAGED,
    OutboxEventType.TICKET_UNMATCHED: TicketStatus.UNMATCHED,
    OutboxEventType.TICKET_FAILED: TicketStatus.FAILED,
}

logger = logging.getLogger(__name__)


def _build_ticket_state(session: Session, ticket: Ticket) -> dict[str, object]:
    state: dict[str, object] = {
        "ticket_id": str(ticket.ticket_id),
        "request": ticket.request,
        "status": ticket.status,
        "triage_attempts": ticket.triage_attempts,
    }
    if ticket.status == TicketStatus.TRIAGED:
        run, version = get_workflow_run_for_ticket(session, ticket.ticket_id)
        missing = get_missing_inputs(run, version)
        state["workflow_run"] = {
            "status": run.status,
            "missing_inputs": [item for item in version.required_inputs if item["key"] in missing],
        }
    elif ticket.status == TicketStatus.UNMATCHED:
        explanation = explain_unmatched(session, ticket)
        # No Steps or scores: the agent asks the User, it doesn't triage.
        state["unmatched"] = {
            "reason": explanation.reason,
            "candidates": [
                {"name": definition.name, "description": version.description}
                for definition, version in explanation.candidates
            ],
        }
    return state


def _build_prompt(
    session: Session, conversation_id: UUID, event: IntakeEventMessage | None = None
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """The system blocks and messages for a Turn's first model call."""
    tickets = fetch_tickets_by_conversation(session, conversation_id)
    system = build_system([_build_ticket_state(session, ticket) for ticket in tickets])
    messages = fetch_latest_messages(session, conversation_id, MESSAGE_WINDOW)
    return system, build_messages(messages, event)


def _read_reply(response: ModelResponse) -> str:
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise ValueError("the model replied with no text")
    return text


def _run_model(
    client: Anthropic,
    transaction: Transaction,
    conversation_id: UUID,
    turn_started_at: datetime,
    allowed_tools: frozenset[str],
    system: list[dict[str, str]],
    messages: list[dict[str, object]],
) -> str:
    """Calls the model, running the tools it asks for, until it replies.

    system and tools stay the same and messages only grow: the API rejects a request whose earlier
    content changed after a thinking block.
    """
    tools = build_tools()
    for call in range(1, MAX_MODEL_CALLS + 1):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": "low"},
            system=system,
            tools=tools,
            messages=messages,
        )
        if response.stop_reason == "end_turn":
            return _read_reply(response)
        if response.stop_reason != "tool_use":
            # A refusal, or a max_tokens cut-off, whose tool calls may be incomplete.
            raise ValueError(f"the model stopped with {response.stop_reason}")
        if call == MAX_MODEL_CALLS:
            # Its tools aren't run: the model would never see their results.
            break
        results = []
        for block in response.content:
            if block.type == "tool_use":
                content, is_error = run_tool(
                    transaction,
                    conversation_id,
                    turn_started_at,
                    allowed_tools,
                    block.name,
                    block.input,
                )
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": content,
                        "is_error": is_error,
                    }
                )
        messages = [
            *messages,
            {"role": "assistant", "content": response.content},
            {"role": "user", "content": results},
        ]
    raise ValueError(f"the model didn't reply within {MAX_MODEL_CALLS} calls")


def run_user_turn(
    client: Anthropic, transaction: Transaction, conversation_id: UUID, content: str
) -> Message:
    """Saves the User's Message, lets the Intake Agent act on it, and returns its saved reply.

    Raises KeyError for an unknown Conversation, ValueError if a Turn is already in progress, and
    TurnLostError if this one outlived its lease. Any other failure becomes FAILURE_REPLY; effects
    already committed stay, and the next Turn's state shows them.
    """
    with transaction() as session:
        turn_started_at = start_user_turn(session, conversation_id, content)
    try:
        with transaction() as session:
            system, messages = _build_prompt(session, conversation_id)
        # No transaction is open from here on, except while a tool runs.
        reply = _run_model(
            client,
            transaction,
            conversation_id,
            turn_started_at,
            USER_TURN_TOOLS,
            system,
            messages,
        )
    except TurnLostError:
        raise
    except Exception:
        # Expected or not: the User gets an answer, and the Conversation isn't left locked until
        # the lease expires.
        logger.exception(f"The Turn in Conversation {conversation_id} failed")
        reply = FAILURE_REPLY
    with transaction() as session:
        return finish_turn(session, conversation_id, turn_started_at, reply)


def _is_stale(session: Session, event: IntakeEventMessage) -> bool:
    """Whether the event was already answered, or its Ticket has moved on since."""
    if fetch_event_reply(session, event.event_id) is not None:
        return True
    try:
        ticket = get_ticket(session, event.payload.ticket_id)
    except KeyError:
        return True
    # The attempt too: a clarified Ticket can be UNMATCHED again, and that has its own event.
    return (
        ticket.status != EVENT_STATUSES[event.event_type]
        or ticket.triage_attempts != event.payload.triage_attempts
    )


def run_event_turn(
    client: Anthropic, transaction: Transaction, event: IntakeEventMessage
) -> Message | None:
    """Lets the Intake Agent speak first about a Ticket that Triage finished; returns its Message.

    Returns None for a stale event: there is nothing to say. Raises TurnInProgressError if another
    Turn holds the lease. Any other failure releases the lease and raises, with no Message saved: an
    apology would mark the event as answered, so a redelivery would never ask the question.
    """
    with transaction() as session:
        try:
            conversation_id = get_ticket(session, event.payload.ticket_id).conversation_id
        except KeyError:
            return None
        turn_started_at = start_turn(session, conversation_id)
    try:
        # A new transaction: the one above read the Ticket before it may have waited for the
        # Conversation's row, so its copy could be out of date.
        with transaction() as session:
            if _is_stale(session, event):
                release_turn(session, conversation_id, turn_started_at)
                return None
            system, messages = _build_prompt(session, conversation_id, event)
        reply = _run_model(
            client,
            transaction,
            conversation_id,
            turn_started_at,
            EVENT_TURN_TOOLS,
            system,
            messages,
        )
        with transaction() as session:
            return finish_turn(session, conversation_id, turn_started_at, reply, event.event_id)
    except Exception:
        # So the redelivery, or the User, doesn't wait for the lease to expire.
        with transaction() as session:
            release_turn(session, conversation_id, turn_started_at)
        raise

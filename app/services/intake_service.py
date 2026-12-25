"""The Intake Agent's Turn: a bounded tool-calling loop (DESIGN.md §12, §19)."""

import logging
from datetime import datetime
from uuid import UUID

from anthropic import Anthropic
from anthropic.types import Message as ModelResponse
from sqlalchemy.orm import Session

from app.database import Transaction
from app.models.enums import TicketStatus
from app.models.orm import Message, Ticket
from app.repositories.message_repository import fetch_latest_messages
from app.repositories.ticket_repository import fetch_tickets_by_conversation
from app.services.conversation_service import TurnLostError, finish_turn, start_user_turn
from app.services.intake_prompt import build_messages, build_system
from app.services.intake_tools import build_tools, run_tool
from app.services.triage_service import explain_unmatched
from app.services.workflow_run_service import get_missing_inputs, get_workflow_run_for_ticket

MODEL = "claude-sonnet-5-6"
# Thinking is always on for this model, and its tokens count against the limit.
MAX_TOKENS = 4096
# Bounds a Turn's cost and time: five calls of about 20 s fit in the 2-minute lease.
MAX_MODEL_CALLS = 5
MESSAGE_WINDOW = 20
FAILURE_REPLY = "Sorry, something went wrong on my side. Please try again."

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
                    transaction, conversation_id, turn_started_at, block.name, block.input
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
            tickets = fetch_tickets_by_conversation(session, conversation_id)
            system = build_system([_build_ticket_state(session, ticket) for ticket in tickets])
            messages = build_messages(
                fetch_latest_messages(session, conversation_id, MESSAGE_WINDOW)
            )
        # No transaction is open from here on, except while a tool runs.
        reply = _run_model(client, transaction, conversation_id, turn_started_at, system, messages)
    except TurnLostError:
        raise
    except Exception:
        # Expected or not: the User gets an answer, and the Conversation isn't left locked until
        # the lease expires.
        logger.exception(f"The Turn in Conversation {conversation_id} failed")
        reply = FAILURE_REPLY
    with transaction() as session:
        return finish_turn(session, conversation_id, turn_started_at, reply)

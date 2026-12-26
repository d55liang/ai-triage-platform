"""The Intake Agent's tools: the model decides what to call, the service decides what's allowed."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app.database import Transaction
from app.models.orm import Ticket
from app.services.conversation_service import check_turn
from app.services.ticket_service import cancel_ticket, clarify_ticket, create_ticket, get_ticket
from app.services.workflow_run_service import (
    get_missing_inputs,
    get_workflow_run_for_ticket,
    submit_workflow_run_inputs,
)

RequestText = Annotated[
    str, Field(min_length=1, max_length=2000, description="One request, as a standalone statement")
]
TicketId = Annotated[UUID, Field(description="ID of a Ticket in this Conversation")]


class CreateTicketInput(BaseModel):
    request: RequestText


class CancelTicketInput(BaseModel):
    ticket_id: TicketId


class ClarifyTicketInput(BaseModel):
    ticket_id: TicketId
    request: RequestText


class SubmitInputsInput(BaseModel):
    ticket_id: TicketId
    # Values are checked by the service, against the Required Inputs of the Run's version.
    inputs: Annotated[
        dict[str, object], Field(min_length=1, description="Required Input values by key")
    ]


def _fetch_own_ticket(session: Session, conversation_id: UUID, ticket_id: UUID) -> Ticket:
    ticket = get_ticket(session, ticket_id)
    if ticket.conversation_id != conversation_id:
        # The same error as a missing Ticket, so the model can't learn that it exists.
        raise KeyError(ticket_id)
    return ticket


def _create(session: Session, conversation_id: UUID, args: CreateTicketInput) -> dict[str, object]:
    ticket = create_ticket(session, conversation_id, args.request)
    return {"ticket_id": str(ticket.ticket_id), "status": ticket.status}


def _cancel(session: Session, conversation_id: UUID, args: CancelTicketInput) -> dict[str, object]:
    _fetch_own_ticket(session, conversation_id, args.ticket_id)
    return {"status": cancel_ticket(session, args.ticket_id).status}


def _clarify(
    session: Session, conversation_id: UUID, args: ClarifyTicketInput
) -> dict[str, object]:
    _fetch_own_ticket(session, conversation_id, args.ticket_id)
    return {"status": clarify_ticket(session, args.ticket_id, args.request).status}


def _submit_inputs(
    session: Session, conversation_id: UUID, args: SubmitInputsInput
) -> dict[str, object]:
    _fetch_own_ticket(session, conversation_id, args.ticket_id)
    try:
        run, _ = get_workflow_run_for_ticket(session, args.ticket_id)
    except KeyError as e:
        # The Ticket exists, so "not found" would mislead the model.
        raise ValueError(args.ticket_id) from e
    run, version = submit_workflow_run_inputs(session, run.run_id, args.inputs)
    return {"run_status": run.status, "missing_inputs": get_missing_inputs(run, version)}


@dataclass(frozen=True)
class Tool:
    description: str
    # Written by hand, not generated: strict mode rejects or ignores constraints such as
    # maxLength, so args_model checks those.
    properties: dict[str, dict[str, str]]
    args_model: type[BaseModel]
    run: Callable[[Session, UUID, BaseModel], dict[str, object]]
    # What a ValueError from the service means to the model.
    rejection: str
    strict: bool = True


REQUEST_PROPERTY = {
    "type": "string",
    "description": "One request as a standalone statement, with only details the User gave",
}
TICKET_ID_PROPERTY = {"type": "string", "description": "The Ticket's ticket_id from <state>"}

TOOLS = {
    "create_ticket": Tool(
        "Create a Ticket for one new request. It is then matched to a workflow in the background.",
        {"request": REQUEST_PROPERTY},
        CreateTicketInput,
        _create,
        "The Ticket can't be created.",
    ),
    "cancel_ticket": Tool(
        "Cancel a Ticket and its workflow run, when the User asks to withdraw it.",
        {"ticket_id": TICKET_ID_PROPERTY},
        CancelTicketInput,
        _cancel,
        "The Ticket can't be cancelled: it has FAILED, or its workflow run has finished.",
    ),
    "clarify_ticket": Tool(
        "Replace an UNMATCHED Ticket's request with a clearer one and match it again. Pass the "
        "whole request rewritten, not only the new detail.",
        {"ticket_id": TICKET_ID_PROPERTY, "request": REQUEST_PROPERTY},
        ClarifyTicketInput,
        _clarify,
        "The Ticket can't be clarified: it isn't UNMATCHED, or its 3 triage attempts are used up.",
    ),
    "submit_inputs": Tool(
        "Submit missing inputs for a TRIAGED Ticket's workflow run. A partial set is fine. Dates "
        "are YYYY-MM-DD strings; numbers and booleans are not strings.",
        {
            "ticket_id": TICKET_ID_PROPERTY,
            "inputs": {"type": "object", "description": "Values by input key, as in <state>"},
        },
        SubmitInputsInput,
        _submit_inputs,
        "The Ticket has no workflow run that is waiting for inputs.",
        # The keys differ per workflow, and strict mode needs every key listed.
        strict=False,
    ),
}


USER_TURN_TOOLS = frozenset(TOOLS)
# Nobody has just asked for anything, so the agent may only pass on values it already has.
EVENT_TURN_TOOLS = frozenset({"submit_inputs"})


def build_tools() -> list[dict[str, object]]:
    """The tools parameter for messages.create: the same on every call and in both kinds of Turn, so
    the prompt prefix can be cached. run_tool enforces what a Turn may use."""
    return [
        {
            "name": name,
            "description": tool.description,
            "strict": tool.strict,
            "input_schema": {
                "type": "object",
                "properties": tool.properties,
                "required": list(tool.properties),
                "additionalProperties": False,
            },
        }
        for name, tool in TOOLS.items()
    ]


def _describe(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()
    )


def run_tool(
    transaction: Transaction,
    conversation_id: UUID,
    turn_started_at: datetime,
    allowed_tools: frozenset[str],
    name: str,
    tool_input: object,
) -> tuple[str, bool]:
    """Runs one tool call in its own transaction; returns the result's text and whether it failed.

    Only errors the model can act on become results. TurnLostError and anything unexpected raise.
    """
    tool = TOOLS.get(name)
    if tool is None:
        return f"There is no tool named {name}.", True
    if name not in allowed_tools:
        return f"{name} needs the User to ask for it, and they haven't written. Ask them.", True
    # Caught outside the transaction block, so a failed tool's writes are rolled back first.
    try:
        args = tool.args_model.model_validate(tool_input)
        with transaction() as session:
            # A Turn that outlived its lease must not act beside the one that replaced it.
            check_turn(session, conversation_id, turn_started_at)
            output = tool.run(session, conversation_id, args)
    # Before ValueError, its parent class: this one says which value is wrong.
    except ValidationError as e:
        return f"Invalid input: {_describe(e)}", True
    except KeyError:
        return "There is no such Ticket in this conversation.", True
    except ValueError:
        return tool.rejection, True
    return json.dumps(output), False

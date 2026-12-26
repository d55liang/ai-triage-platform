"""Agent-initiated Turns with a scripted model. run_event_turn is called directly, because only the
intake worker starts one; what it did is read back over HTTP.

Only the live test at the end reaches the API; it's marked llm and runs only with pytest -m llm.
"""

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from anthropic import Anthropic
from anthropic.types import Message as ModelResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import Transaction
from app.dependencies import get_anthropic_client
from app.models.enums import MessageAuthor, OutboxEventType, TicketStatus, WorkflowRunStatus
from app.models.orm import Message
from app.models.queue import IntakeEventMessage
from app.services.conversation_service import TurnInProgressError, TurnLostError
from app.services.intake_service import run_event_turn
from app.services.ticket_service import clarify_ticket
from app.services.triage_service import fail_ticket
from tests.fakes import FakeAnthropicClient, model_response, tool_call
from tests.helpers import (
    create_ticket,
    lease_of,
    reply_to,
    set_lease,
    state_text,
    tickets_of,
    tool_results,
    transcript,
    triage,
)

TRIAGED = OutboxEventType.TICKET_TRIAGED
UNMATCHED = OutboxEventType.TICKET_UNMATCHED
FAILED = OutboxEventType.TICKET_FAILED


def make_event(
    ticket_id: UUID, event_type: str = UNMATCHED, triage_attempts: int = 1
) -> IntakeEventMessage:
    """Validated from the JSON envelope, as the worker will receive it."""
    body = {
        "event_id": str(uuid4()),
        "event_type": event_type,
        "payload": {"ticket_id": str(ticket_id), "triage_attempts": triage_attempts},
    }
    return IntakeEventMessage.model_validate_json(json.dumps(body))


@pytest.fixture
def failed_ticket(session: Session, conversation_id: str) -> UUID:
    ticket_id = create_ticket(session, conversation_id)
    assert fail_ticket(session, ticket_id)
    return ticket_id


def test_only_finished_ticket_events_are_accepted() -> None:
    with pytest.raises(ValidationError):
        make_event(uuid4(), OutboxEventType.TICKET_QUEUED)


# Speaking first


@pytest.mark.parametrize(
    ("fixture", "event_type", "attempts", "in_state"),
    [
        ("awaiting_ticket", TRIAGED, 1, '"missing_inputs": [{"key": "budget"'),
        ("unmatched_ticket", UNMATCHED, 1, '"reason": "SPLIT"'),
        ("failed_ticket", FAILED, 0, '"status": "FAILED"'),
    ],
)
def test_agent_speaks_first(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    anthropic_client: FakeAnthropicClient,
    request: pytest.FixtureRequest,
    fixture: str,
    event_type: OutboxEventType,
    attempts: int,
    in_state: str,
) -> None:
    ticket_id = request.getfixturevalue(fixture)
    anthropic_client.script = [model_response("About your request...")]

    reply = run_event_turn(
        anthropic_client, transaction, make_event(ticket_id, event_type, attempts)
    )

    assert reply is not None
    # The event itself isn't stored: only what the agent said.
    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "About your request...")]
    assert lease_of(session, conversation_id) is None
    [message] = anthropic_client.calls[0]["messages"]
    assert message["role"] == "user"
    assert event_type in message["content"]
    assert str(ticket_id) in message["content"]
    assert in_state in state_text(anthropic_client)


def test_event_follows_the_conversation_so_far(
    client: TestClient,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    anthropic_client.script = [model_response("On it."), model_response("Which one?")]
    reply_to(client, conversation_id, "I need a laptop")

    run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    *history, event = anthropic_client.calls[1]["messages"]
    assert history == [
        {"role": "user", "content": "I need a laptop"},
        {"role": "assistant", "content": "On it."},
    ]
    assert event["role"] == "user"
    # Same instructions and tools as a User-started Turn, so the prompt prefix can be cached.
    user_turn, event_turn = anthropic_client.calls
    assert event_turn["system"][0] == user_turn["system"][0]
    assert event_turn["tools"] == user_turn["tools"]


def test_event_joins_an_unanswered_user_message(
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    # What a crashed User Turn leaves behind.
    session.add(
        Message(
            message_id=uuid4(),
            conversation_id=UUID(conversation_id),
            author=MessageAuthor.USER,
            content="Any news?",
        )
    )
    session.flush()
    anthropic_client.script = [model_response("Which one?")]

    run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    [message] = anthropic_client.calls[0]["messages"]
    assert message["content"].startswith("Any news?")
    assert str(unmatched_ticket) in message["content"]


# Tools


def test_agent_submits_inputs_the_request_already_had(
    client: TestClient,
    transaction: Transaction,
    awaiting_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    anthropic_client.script = [
        model_response(
            tool_call("submit_inputs", ticket_id=str(awaiting_ticket), inputs={"budget": 2000})
        ),
        model_response("Your laptop request is under way."),
    ]

    run_event_turn(anthropic_client, transaction, make_event(awaiting_ticket, TRIAGED))

    run = client.get(f"/api/tickets/{awaiting_ticket}/workflow-run").json()
    assert run["status"] == WorkflowRunStatus.READY
    assert run["inputs"] == {"budget": 2000}


def test_tools_the_user_must_ask_for_are_rejected(
    client: TestClient,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    ticket_id = str(unmatched_ticket)
    before = tickets_of(client, conversation_id)
    anthropic_client.script = [
        model_response(
            tool_call("create_ticket", request="Order a monitor"),
            tool_call("cancel_ticket", ticket_id=ticket_id),
            tool_call("clarify_ticket", ticket_id=ticket_id, request="Order a laptop"),
        ),
        model_response("Which one did you mean?"),
    ]

    run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    results = tool_results(anthropic_client)
    assert [result["is_error"] for result in results] == [True, True, True]
    assert tickets_of(client, conversation_id) == before
    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "Which one did you mean?")]


# Stale events: no model call, no Message, and the Conversation is left free


def test_redelivered_event_is_answered_once(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    event = make_event(unmatched_ticket)
    anthropic_client.script = [model_response("Which one?")]

    assert run_event_turn(anthropic_client, transaction, event) is not None
    assert run_event_turn(anthropic_client, transaction, event) is None

    assert len(anthropic_client.calls) == 1
    assert len(transcript(client, conversation_id)) == 1
    assert lease_of(session, conversation_id) is None


@pytest.mark.parametrize("change", ["cancel", "delete"])
def test_event_for_a_ticket_that_moved_on_is_skipped(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
    change: str,
) -> None:
    if change == "cancel":
        assert client.post(f"/api/tickets/{unmatched_ticket}/cancel").status_code == 200
    else:
        assert client.delete(f"/api/tickets/{unmatched_ticket}").is_success

    assert run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket)) is None

    assert anthropic_client.calls == []
    assert transcript(client, conversation_id) == []
    assert lease_of(session, conversation_id) is None


def test_event_from_an_earlier_attempt_is_skipped(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    # Clarified before the first event was handled, and UNMATCHED again: the status alone matches.
    clarify_ticket(session, unmatched_ticket, "Order a laptop with software")
    split = ({"Laptop Request": "0.95"}, {"Software Request": "0.90"})
    assert triage(session, unmatched_ticket, *split) == TicketStatus.UNMATCHED
    anthropic_client.script = [model_response("Which one?")]

    first = make_event(unmatched_ticket, triage_attempts=1)
    second = make_event(unmatched_ticket, triage_attempts=2)
    assert run_event_turn(anthropic_client, transaction, first) is None
    assert lease_of(session, conversation_id) is None
    assert run_event_turn(anthropic_client, transaction, second) is not None

    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "Which one?")]


# Lease


def test_busy_conversation_raises_and_keeps_the_other_turn(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    set_lease(session, conversation_id, timedelta(seconds=119))
    held = lease_of(session, conversation_id)

    with pytest.raises(TurnInProgressError):
        run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    assert lease_of(session, conversation_id) == held
    assert anthropic_client.calls == []
    assert transcript(client, conversation_id) == []


def test_turn_that_loses_its_lease_saves_nothing(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    newer = []

    def lose_lease_then_reply(_: dict) -> ModelResponse:
        set_lease(session, conversation_id, timedelta(seconds=1))
        newer.append(lease_of(session, conversation_id))
        return model_response("Too late.")

    anthropic_client.script = [lose_lease_then_reply]

    with pytest.raises(TurnLostError):
        run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    assert transcript(client, conversation_id) == []
    assert lease_of(session, conversation_id) == newer[0]


# Failures


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("the API is down"),
        model_response("I can't help with that.", stop_reason="refusal"),
    ],
    ids=["error", "refusal"],
)
def test_failed_turn_saves_nothing_and_can_be_retried(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
    failure: Exception | ModelResponse,
) -> None:
    event = make_event(unmatched_ticket)
    anthropic_client.script = [failure, model_response("Which one?")]

    with pytest.raises((RuntimeError, ValueError)) as raised:
        run_event_turn(anthropic_client, transaction, event)

    # The worker waits and retries on that one, which wouldn't help here.
    assert not isinstance(raised.value, TurnInProgressError)
    assert transcript(client, conversation_id) == []
    assert lease_of(session, conversation_id) is None
    assert run_event_turn(anthropic_client, transaction, event) is not None
    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "Which one?")]


def test_second_reply_to_one_event_is_refused_by_the_database(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    event = make_event(unmatched_ticket)

    def answered_meanwhile(_: dict) -> ModelResponse:
        session.add(
            Message(
                message_id=uuid4(),
                conversation_id=UUID(conversation_id),
                author=MessageAuthor.INTAKE_AGENT,
                content="Which one?",
                outbox_event_id=event.event_id,
            )
        )
        session.flush()
        return model_response("Which one, again?")

    anthropic_client.script = [answered_meanwhile]

    with pytest.raises(IntegrityError):
        run_event_turn(anthropic_client, transaction, event)

    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "Which one?")]
    assert lease_of(session, conversation_id) is None


def test_no_transaction_is_open_during_a_model_call(
    session: Session,
    transaction: Transaction,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    open_transactions = []

    def check(_: dict) -> ModelResponse:
        # Each of the Turn's transactions is a savepoint here.
        open_transactions.append(session.in_nested_transaction())
        return model_response("Which one?")

    anthropic_client.script = [check]

    run_event_turn(anthropic_client, transaction, make_event(unmatched_ticket))

    assert open_transactions == [False]


@pytest.mark.llm
def test_live_turn_asks_for_the_missing_input(
    client: TestClient, transaction: Transaction, conversation_id: str, awaiting_ticket: UUID
) -> None:
    model = get_anthropic_client()
    assert isinstance(model, Anthropic)

    run_event_turn(model, transaction, make_event(awaiting_ticket, TRIAGED))

    [(author, content)] = transcript(client, conversation_id)
    assert author == "INTAKE_AGENT"
    assert "budget" in content.lower()
    # Nobody gave a budget, so none may be made up.
    run = client.get(f"/api/tickets/{awaiting_ticket}/workflow-run").json()
    assert run["inputs"] == {}

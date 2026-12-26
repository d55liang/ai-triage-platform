"""The intake worker's handling of one message, with a scripted model and the rolled-back session.

Returning means the worker deletes the message; raising means it stays for redelivery. What a Turn
itself does is tested in test_intake_events.py.
"""

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.database import Transaction
from app.queue import INTAKE_EVENTS_QUEUE_URL, receive_message
from app.services.conversation_service import TurnInProgressError
from app.services.outbox_service import publish_pending_events
from app.workers import intake
from app.workers.intake import handle_event
from tests.fakes import FakeAnthropicClient, model_response
from tests.helpers import lease_of, set_lease, state_text, transcript


class FakeClock:
    """Stands in for the worker's time module: sleeping only moves the clock, and may free a lease."""

    def __init__(self) -> None:
        self.now = 0.0
        self.free_at: float | None = None
        self.free = lambda: None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.free_at is not None and self.now >= self.free_at:
            self.free()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(intake, "time", clock)
    return clock


def unmatched_message(ticket_id: UUID, triage_attempts: int = 1) -> str:
    return json.dumps(
        {
            "event_id": str(uuid4()),
            "event_type": "ticket.unmatched",
            "payload": {"ticket_id": str(ticket_id), "triage_attempts": triage_attempts},
        }
    )


@pytest.mark.usefixtures("empty_queues")
def test_finished_ticket_reaches_the_user(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    awaiting_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    """The whole path after Triage: outbox, relay, queue, worker, Message."""
    publish_pending_events(session)
    message = receive_message(INTAKE_EVENTS_QUEUE_URL, wait_seconds=1)
    assert message is not None
    anthropic_client.script = [model_response("What's your budget?")]

    handle_event(message.body, anthropic_client, transaction)

    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "What's your budget?")]
    assert str(awaiting_ticket) in state_text(anthropic_client)
    # The same message delivered again.
    handle_event(message.body, anthropic_client, transaction)
    assert len(anthropic_client.calls) == 1


def test_worker_waits_for_a_busy_conversation(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
    clock: FakeClock,
) -> None:
    set_lease(session, conversation_id, timedelta(seconds=1))
    clock.free_at = 3
    # As if expired: the other Turn is over either way.
    clock.free = lambda: set_lease(session, conversation_id, timedelta(minutes=3))
    anthropic_client.script = [model_response("Which one?")]

    handle_event(unmatched_message(unmatched_ticket), anthropic_client, transaction)

    assert clock.now == 3
    assert transcript(client, conversation_id) == [("INTAKE_AGENT", "Which one?")]


def test_worker_gives_up_after_25_seconds(
    client: TestClient,
    session: Session,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
    clock: FakeClock,
) -> None:
    set_lease(session, conversation_id, timedelta(seconds=1))
    held = lease_of(session, conversation_id)

    with pytest.raises(TurnInProgressError):
        handle_event(unmatched_message(unmatched_ticket), anthropic_client, transaction)

    assert clock.now == 25
    assert anthropic_client.calls == []
    assert transcript(client, conversation_id) == []
    assert lease_of(session, conversation_id) == held


def test_failed_turn_is_left_for_redelivery(
    client: TestClient,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
    clock: FakeClock,
) -> None:
    # A refusal raises ValueError, TurnInProgressError's parent, but waiting wouldn't help it.
    anthropic_client.script = [model_response("No.", stop_reason="refusal")]

    with pytest.raises(ValueError, match="refusal"):
        handle_event(unmatched_message(unmatched_ticket), anthropic_client, transaction)

    assert len(anthropic_client.calls) == 1
    assert clock.now == 0
    assert transcript(client, conversation_id) == []


def test_stale_event_is_dropped(
    client: TestClient,
    transaction: Transaction,
    conversation_id: str,
    unmatched_ticket: UUID,
    anthropic_client: FakeAnthropicClient,
) -> None:
    message = unmatched_message(unmatched_ticket, triage_attempts=2)

    handle_event(message, anthropic_client, transaction)

    assert anthropic_client.calls == []
    assert transcript(client, conversation_id) == []


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        json.dumps(
            {
                "event_id": str(uuid4()),
                "event_type": "ticket.queued",
                "payload": {"ticket_id": str(uuid4())},
            }
        ),
    ],
    ids=["not-json", "wrong-queue"],
)
def test_malformed_message_raises(
    transaction: Transaction, anthropic_client: FakeAnthropicClient, body: str
) -> None:
    with pytest.raises(ValidationError):
        handle_event(body, anthropic_client, transaction)


def test_worker_needs_an_api_key_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # The SDK's client accepts a missing key until its first call, which would spend every event.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    with pytest.raises(KeyError, match="ANTHROPIC_API_KEY"):
        intake.run()

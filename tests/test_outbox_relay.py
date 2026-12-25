import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.enums import OutboxEventType
from app.models.orm import OutboxEvent
from app.queue import TRIAGE_QUEUE_URL, sqs_client
from app.services.outbox_service import publish_pending_events
from tests.helpers import create_conversation

REQUEST = "Replace a dead laptop"

pytestmark = pytest.mark.usefixtures("empty_queues")


def create_ticket(client: TestClient) -> str:
    response = client.post(
        "/api/tickets",
        json={"conversation_id": create_conversation(client), "request": REQUEST},
    )
    assert response.status_code == 201
    return response.json()["ticket_id"]


def receive_bodies() -> list[dict]:
    response = sqs_client.receive_message(
        QueueUrl=TRIAGE_QUEUE_URL, MaxNumberOfMessages=10, WaitTimeSeconds=1
    )
    return [json.loads(message["Body"]) for message in response.get("Messages", [])]


def get_event(session: Session, ticket_id: str) -> OutboxEvent:
    return session.scalars(
        select(OutboxEvent).where(OutboxEvent.payload["ticket_id"].astext == ticket_id)
    ).one()


def test_publish_sends_queued_ticket_event(client: TestClient, session: Session) -> None:
    ticket_id = create_ticket(client)
    event = get_event(session, ticket_id)

    assert publish_pending_events(session) == 1

    assert receive_bodies() == [
        {
            "event_id": str(event.event_id),
            "event_type": OutboxEventType.TICKET_QUEUED,
            "payload": {"ticket_id": ticket_id},
        }
    ]
    assert get_event(session, ticket_id).published_at is not None


def test_published_event_is_not_sent_again(client: TestClient, session: Session) -> None:
    create_ticket(client)
    publish_pending_events(session)
    receive_bodies()

    assert publish_pending_events(session) == 0
    assert receive_bodies() == []


def test_publish_sends_at_most_one_batch(client: TestClient, session: Session) -> None:
    for _ in range(11):
        create_ticket(client)

    assert publish_pending_events(session) == 10
    assert publish_pending_events(session) == 1

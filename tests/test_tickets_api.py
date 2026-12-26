from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.enums import OutboxEventType, TicketStatus
from app.models.orm import OutboxEvent, Ticket
from tests.helpers import create_conversation, create_ticket

LIST_LENGTH = 10


def get_ticket(client: TestClient, ticket_id: str) -> dict:
    response = client.get(f"/api/tickets/{ticket_id}")
    assert response.status_code == 200
    assert response.json()["ticket_id"] == ticket_id
    return response.json()


def new_ticket(client: TestClient, session: Session) -> dict:
    ticket_id = create_ticket(session, create_conversation(client))
    return get_ticket(client, str(ticket_id))


def set_status(session: Session, ticket_id: str, status: TicketStatus) -> None:
    """Only cancelling changes a status through the API so far, so tests set the rest directly."""
    session.get(Ticket, UUID(ticket_id)).status = status
    session.flush()


def test_create_ticket_writes_queued_event(client: TestClient, session: Session) -> None:
    ticket = new_ticket(client, session)

    # The outbox has no API, so the event is read from the database.
    events = session.scalars(
        select(OutboxEvent).where(OutboxEvent.payload["ticket_id"].astext == ticket["ticket_id"])
    ).all()

    assert len(events) == 1
    assert events[0].event_type == OutboxEventType.TICKET_QUEUED
    assert events[0].payload == {"ticket_id": ticket["ticket_id"]}
    assert events[0].published_at is None


def test_get_ticket(client: TestClient, session: Session) -> None:
    ticket = new_ticket(client, session)

    response = client.get(f"/api/tickets/{ticket['ticket_id']}")

    assert response.status_code == 200
    assert response.json() == ticket


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_list_tickets(client: TestClient, session: Session) -> None:
    tickets = [new_ticket(client, session) for _ in range(LIST_LENGTH)]

    response = client.get("/api/tickets")
    assert response.status_code == 200

    ids = {ticket["ticket_id"] for ticket in response.json()["data"]}
    assert ids == {ticket["ticket_id"] for ticket in tickets}


def test_tickets_cannot_be_created_or_edited_directly(client: TestClient, session: Session) -> None:
    ticket = new_ticket(client, session)

    created = client.post("/api/tickets", json=ticket)
    edited = client.patch(f"/api/tickets/{ticket['ticket_id']}", json={"request": "Other"})

    assert (created.status_code, edited.status_code) == (405, 405)


def test_delete_ticket(client: TestClient, session: Session) -> None:
    ticket = new_ticket(client, session)

    response_delete = client.delete(f"/api/tickets/{ticket['ticket_id']}")
    assert response_delete.status_code == 200
    assert response_delete.json() == ticket

    response_get = client.get(f"/api/tickets/{ticket['ticket_id']}")
    assert response_get.status_code == 404


@pytest.mark.parametrize(
    "status",
    [
        TicketStatus.QUEUED,
        TicketStatus.TRIAGING,
        TicketStatus.UNMATCHED,
    ],
)
def test_cancel_ticket(client: TestClient, session: Session, status: TicketStatus) -> None:
    ticket = new_ticket(client, session)
    set_status(session, ticket["ticket_id"], status)

    response = client.post(f"/api/tickets/{ticket['ticket_id']}/cancel")

    assert response.status_code == 200
    assert response.json() == {**ticket, "status": TicketStatus.CANCELLED}
    assert get_ticket(client, ticket["ticket_id"])["status"] == TicketStatus.CANCELLED


def test_cancel_ticket_twice_succeeds(client: TestClient, session: Session) -> None:
    ticket = new_ticket(client, session)

    response_first = client.post(f"/api/tickets/{ticket['ticket_id']}/cancel")
    response_second = client.post(f"/api/tickets/{ticket['ticket_id']}/cancel")

    assert response_first.status_code == 200
    assert response_second.status_code == 200
    assert response_second.json() == response_first.json()


# A TRIAGED Ticket always has a Run, so its cancel tests are in test_workflow_runs_api.py.
@pytest.mark.parametrize("status", [TicketStatus.FAILED])
def test_cancel_rejected_for_status(
    client: TestClient, session: Session, status: TicketStatus
) -> None:
    ticket = new_ticket(client, session)
    set_status(session, ticket["ticket_id"], status)

    response = client.post(f"/api/tickets/{ticket['ticket_id']}/cancel")

    assert response.status_code == 409
    assert get_ticket(client, ticket["ticket_id"])["status"] == status


def test_unknown_ticket_returns_404(client: TestClient) -> None:
    ticket_id = uuid4()

    response_get = client.get(f"/api/tickets/{ticket_id}")
    assert response_get.status_code == 404

    response_delete = client.delete(f"/api/tickets/{ticket_id}")
    assert response_delete.status_code == 404

    response_cancel = client.post(f"/api/tickets/{ticket_id}/cancel")
    assert response_cancel.status_code == 404


def test_malformed_ticket_id_returns_422(client: TestClient) -> None:
    malformed_id = "123abc"

    response_get = client.get(f"/api/tickets/{malformed_id}")
    assert response_get.status_code == 422

    response_cancel = client.post(f"/api/tickets/{malformed_id}/cancel")
    assert response_cancel.status_code == 422

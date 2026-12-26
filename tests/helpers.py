"""Set-up shared across test files."""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.enums import OutboxEventType, TicketStatus
from app.models.orm import Conversation, OutboxEvent
from app.models.triage import MatchResult
from app.services import ticket_service
from app.services.triage_service import ProviderScores, claim_ticket, finish_triage
from tests.fakes import FakeAnthropicClient

REQUEST = "Replace a dead laptop"
BUDGET = {"key": "budget", "description": "Maximum spend in USD", "type": "number"}


def create_conversation(client: TestClient, user_id: str = "user-1") -> str:
    response = client.post("/api/conversations", json={"user_id": user_id})
    assert response.status_code == 201
    return response.json()["conversation_id"]


def create_ticket(session: Session, conversation_id: str, request: str = REQUEST) -> UUID:
    """Calls the service: only the Intake Agent creates Tickets, so no endpoint does."""
    return ticket_service.create_ticket(session, UUID(conversation_id), request).ticket_id


def send(client: TestClient, conversation_id: str, content: str = "I need a laptop") -> Response:
    return client.post(f"/api/conversations/{conversation_id}/messages", json={"content": content})


def reply_to(client: TestClient, conversation_id: str, content: str = "I need a laptop") -> str:
    response = send(client, conversation_id, content)
    assert response.status_code == 201
    assert response.json()["author"] == "INTAKE_AGENT"
    return response.json()["content"]


def transcript(client: TestClient, conversation_id: str) -> list[tuple[str, str]]:
    response = client.get(f"/api/conversations/{conversation_id}/messages")
    assert response.status_code == 200
    return [(message["author"], message["content"]) for message in response.json()["data"]]


def tickets_of(client: TestClient, conversation_id: str) -> list[dict]:
    response = client.get(f"/api/conversations/{conversation_id}")
    assert response.status_code == 200
    return response.json()["tickets"]


def tool_results(model: FakeAnthropicClient, call: int = -1) -> list[dict]:
    """The tool results the model was sent in its given call."""
    return model.calls[call]["messages"][-1]["content"]


def state_text(model: FakeAnthropicClient, call: int = 0) -> str:
    """The injected state: the second system block."""
    return model.calls[call]["system"][1]["text"]


def lease_of(session: Session, conversation_id: str) -> object:
    return session.scalar(
        select(Conversation.turn_started_at).where(
            Conversation.conversation_id == UUID(conversation_id)
        )
    )


def set_lease(session: Session, conversation_id: str, age: timedelta) -> None:
    """now() is fixed inside a test's transaction, so a lease's age is set by hand."""
    session.execute(
        update(Conversation)
        .where(Conversation.conversation_id == UUID(conversation_id))
        .values(turn_started_at=func.now() - age)
    )


def create_definition(client: TestClient, name: str, required_inputs: list[dict]) -> None:
    response = client.post(
        "/api/workflow-definitions",
        json={
            "name": name,
            "description": f"Handles {name}",
            "confidence_threshold": "0.80",
            "steps": [{"name": "Do it", "instructions": "SECRET STEP"}],
            "required_inputs": required_inputs,
            "sample_requests": [name],
        },
    )
    assert response.status_code == 201


def triage(session: Session, ticket_id: UUID, *providers: dict[str, str]) -> TicketStatus:
    """Finishes one Triage attempt with each provider's scores by definition name; others 0.10."""
    claim = claim_ticket(session, ticket_id)
    assert claim is not None
    scores = [
        ProviderScores(
            f"provider-{i}",
            "model",
            [
                MatchResult(
                    version_id=version.version_id,
                    match_confidence=Decimal(confidences.get(definition.name, "0.10")),
                )
                for definition, version in claim.candidates
            ],
        )
        for i, confidences in enumerate(providers)
    ]
    return finish_triage(session, claim, scores)


def finished_events(session: Session, ticket_id: UUID) -> list[tuple[str, dict]]:
    """The type and payload of each event Triage wrote about a Ticket it finished."""
    events = session.scalars(
        select(OutboxEvent).where(
            OutboxEvent.payload["ticket_id"].astext == str(ticket_id),
            OutboxEvent.event_type != OutboxEventType.TICKET_QUEUED,
        )
    )
    return [(event.event_type, event.payload) for event in events]

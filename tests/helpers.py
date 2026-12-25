"""Set-up shared across test files."""

from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.services import ticket_service

REQUEST = "Replace a dead laptop"


def create_conversation(client: TestClient, user_id: str = "user-1") -> str:
    response = client.post("/api/conversations", json={"user_id": user_id})
    assert response.status_code == 201
    return response.json()["conversation_id"]


def create_ticket(session: Session, conversation_id: str, request: str = REQUEST) -> UUID:
    """Calls the service: only the Intake Agent creates Tickets, so no endpoint does."""
    return ticket_service.create_ticket(session, UUID(conversation_id), request).ticket_id

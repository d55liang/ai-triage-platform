"""API calls shared across test files."""

from fastapi.testclient import TestClient


def create_conversation(client: TestClient, user_id: str = "user-1") -> str:
    response = client.post("/api/conversations", json={"user_id": user_id})
    assert response.status_code == 201
    return response.json()["conversation_id"]

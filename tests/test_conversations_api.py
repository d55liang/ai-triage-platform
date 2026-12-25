"""Conversation API tests. Only a Turn writes Messages (test_intake_api.py), so these save them
directly."""

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.main import app
from app.models.enums import MessageAuthor
from app.models.orm import Conversation, Message
from app.repositories.message_repository import save_message
from tests.helpers import create_conversation, create_ticket


def add_messages(session: Session, conversation_id: str, *contents: str) -> list[str]:
    """Saves one Message per content, alternating authors from the User; returns their IDs."""
    authors = [MessageAuthor.USER, MessageAuthor.INTAKE_AGENT]
    ids = []
    for i, content in enumerate(contents):
        message = {
            "message_id": uuid4(),
            "conversation_id": UUID(conversation_id),
            "author": authors[i % 2],
            "content": content,
        }
        ids.append(str(save_message(session, message).message_id))
    return ids


def list_messages(client: TestClient, conversation_id: str, **params: object) -> list[dict]:
    response = client.get(f"/api/conversations/{conversation_id}/messages", params=params)
    assert response.status_code == 200
    return response.json()["data"]


def test_create_conversation(client: TestClient) -> None:
    response = client.post("/api/conversations", json={"user_id": "user-1"})

    assert response.status_code == 201
    conversation = response.json()
    # Exactly these fields: the Turn lease is internal.
    assert conversation.keys() == {"conversation_id", "user_id", "created_at"}
    assert conversation["user_id"] == "user-1"


@pytest.mark.parametrize("body", [{}, {"user_id": None}, {"user_id": ""}])
def test_create_conversation_requires_user_id(client: TestClient, body: dict) -> None:
    assert client.post("/api/conversations", json=body).status_code == 422


def test_user_can_have_several_conversations(client: TestClient) -> None:
    assert create_conversation(client) != create_conversation(client)


def test_get_conversation_without_tickets(client: TestClient) -> None:
    created = client.post("/api/conversations", json={"user_id": "user-1"}).json()

    response = client.get(f"/api/conversations/{created['conversation_id']}")

    assert response.status_code == 200
    assert response.json() == {**created, "tickets": []}


def test_get_conversation_returns_only_its_tickets(client: TestClient, session: Session) -> None:
    mine, other = create_conversation(client), create_conversation(client)
    expected = {str(create_ticket(session, mine, request)): request for request in ("One", "Two")}
    create_ticket(session, other)

    response = client.get(f"/api/conversations/{mine}")

    assert response.status_code == 200
    tickets = response.json()["tickets"]
    assert {ticket["ticket_id"]: ticket["request"] for ticket in tickets} == expected
    assert {ticket["conversation_id"] for ticket in tickets} == {mine}


def test_list_messages_empty(client: TestClient) -> None:
    assert list_messages(client, create_conversation(client)) == []


def test_list_messages_oldest_first(client: TestClient, session: Session) -> None:
    conversation_id = create_conversation(client)
    # Enough Messages that random UUIDs couldn't put them in order by chance.
    contents = [f"message {i}" for i in range(10)]
    ids = add_messages(session, conversation_id, *contents)

    messages = list_messages(client, conversation_id)

    assert [message["message_id"] for message in messages] == ids
    assert [message["content"] for message in messages] == contents
    assert [message["author"] for message in messages[:2]] == ["USER", "INTAKE_AGENT"]
    # Exactly these fields: outbox_event_id is internal.
    assert messages[0].keys() == {"message_id", "author", "content", "created_at"}


def test_list_messages_after(client: TestClient, session: Session) -> None:
    conversation_id = create_conversation(client)
    ids = add_messages(session, conversation_id, "one", "two", "three")

    after_first = list_messages(client, conversation_id, after=ids[0])
    after_last = list_messages(client, conversation_id, after=ids[-1])

    assert [message["content"] for message in after_first] == ["two", "three"]
    assert after_last == []


def test_paging_with_tied_times_returns_every_message_once(
    client: TestClient, session: Session
) -> None:
    conversation_id = create_conversation(client)
    ids = add_messages(session, conversation_id, "one", "two", "three", "four", "five")
    first = session.get(Message, UUID(ids[0]))
    session.execute(
        update(Message)
        .where(Message.conversation_id == UUID(conversation_id))
        .values(created_at=first.created_at)
    )

    seen = []
    params = {"limit": 2}
    while page := list_messages(client, conversation_id, **params):
        assert len(page) <= 2
        seen += [message["message_id"] for message in page]
        assert len(seen) <= len(ids)
        params["after"] = seen[-1]

    assert sorted(seen) == sorted(ids)


def test_list_messages_excludes_other_conversations(client: TestClient, session: Session) -> None:
    mine, other = create_conversation(client), create_conversation(client)
    add_messages(session, mine, "mine")
    add_messages(session, other, "other")

    assert [message["content"] for message in list_messages(client, mine)] == ["mine"]


def test_after_from_another_conversation_returns_404(client: TestClient, session: Session) -> None:
    mine, other = create_conversation(client), create_conversation(client)
    [other_id] = add_messages(session, other, "other")

    for after in (other_id, uuid4()):
        response = client.get(f"/api/conversations/{mine}/messages", params={"after": str(after)})
        assert response.status_code == 404


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"after": "123abc"}])
def test_list_messages_rejects_bad_params(client: TestClient, params: dict) -> None:
    conversation_id = create_conversation(client)

    response = client.get(f"/api/conversations/{conversation_id}/messages", params=params)

    assert response.status_code == 422


@pytest.mark.parametrize("path", ["", "/messages"])
def test_unknown_or_malformed_conversation(client: TestClient, path: str) -> None:
    assert client.get(f"/api/conversations/{uuid4()}{path}").status_code == 404
    assert client.get(f"/api/conversations/123abc{path}").status_code == 422


def test_create_conversation_commits() -> None:
    """Uses the real get_session, so the row persists and must be removed here."""
    conversation_id = UUID(create_conversation(TestClient(app)))

    try:
        with SessionLocal() as session:
            assert session.get(Conversation, conversation_id) is not None
    finally:
        with SessionLocal.begin() as session:
            session.execute(
                delete(Conversation).where(Conversation.conversation_id == conversation_id)
            )

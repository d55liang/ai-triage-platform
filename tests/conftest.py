import os

# Hard-set, not setdefault: nothing in the shell or .env may point tests at Aurora.
os.environ["DATABASE_URL"] = "postgresql+psycopg://postgres@127.0.0.1:5433/ai_triage_test"
# Likewise for SQS: ElasticMQ from docker-compose.yml, never AWS.
os.environ["SQS_ENDPOINT_URL"] = "http://127.0.0.1:9324"
os.environ["TRIAGE_QUEUE_URL"] = "http://127.0.0.1:9324/000000000000/triage"
os.environ["TRIAGE_DLQ_URL"] = "http://127.0.0.1:9324/000000000000/triage-dlq"
os.environ["INTAKE_EVENTS_QUEUE_URL"] = "http://127.0.0.1:9324/000000000000/intake-events"
os.environ["AWS_REGION"] = "us-east-2"

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import Transaction, engine, get_session
from app.dependencies import get_anthropic_client, get_transaction
from app.main import app
from app.models.enums import TicketStatus
from app.queue import sqs_client
from tests.fakes import FakeAnthropicClient
from tests.helpers import BUDGET, create_conversation, create_definition, create_ticket, triage

QUEUES = ["triage", "triage-dlq", "intake-events", "intake-events-dlq"]
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def alembic_config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture(scope="session", autouse=True)
def migrated_database(alembic_config: Config) -> None:
    command.upgrade(alembic_config, "head")


@pytest.fixture
def empty_queues() -> Iterator[None]:
    """The queues aren't rolled back with the database, so a test starts and ends with them empty."""
    # By name: the app has no URL for intake-events-dlq, which nothing consumes.
    urls = [sqs_client.get_queue_url(QueueName=name)["QueueUrl"] for name in QUEUES]
    for queue_url in urls:
        sqs_client.purge_queue(QueueUrl=queue_url)
    yield
    for queue_url in urls:
        sqs_client.purge_queue(QueueUrl=queue_url)


@pytest.fixture
def session() -> Iterator[Session]:
    """Shared with `client`, so a test can set up states the API can't reach yet."""
    with Session(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def transaction(session: Session) -> Transaction:
    """Stands in for SessionLocal.begin: a savepoint on the test session, so every commit made by a
    request, a Turn or a worker is undone with the test."""

    @contextmanager
    def savepoint() -> Iterator[Session]:
        # It flushes on success and rolls back only this transaction on failure.
        try:
            with session.begin_nested():
                yield session
        except Exception:
            # A rolled-back savepoint can leave objects that UPDATE ... RETURNING refreshed in the
            # identity map; a real transaction would start with a fresh session and never see them.
            session.expire_all()
            raise

    return savepoint


@pytest.fixture
def anthropic_client() -> FakeAnthropicClient:
    """The model behind `client`. A test sets its script; without one, every Turn fails."""
    return FakeAnthropicClient([])


@pytest.fixture
def client(transaction: Transaction, anthropic_client: FakeAnthropicClient) -> Iterator[TestClient]:
    """API client whose writes are all undone, and which never reaches the Anthropic API."""

    def override_get_session() -> Iterator[Session]:
        with transaction() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_transaction] = lambda: transaction
    app.dependency_overrides[get_anthropic_client] = lambda: anthropic_client
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def conversation_id(client: TestClient) -> str:
    return create_conversation(client)


@pytest.fixture
def awaiting_ticket(client: TestClient, session: Session, conversation_id: str) -> UUID:
    """A TRIAGED Ticket whose Run still needs a budget."""
    create_definition(client, "Laptop Request", [BUDGET])
    ticket_id = create_ticket(session, conversation_id)
    agreed = {"Laptop Request": "0.95"}
    assert triage(session, ticket_id, agreed, agreed) == TicketStatus.TRIAGED
    return ticket_id


@pytest.fixture
def unmatched_ticket(client: TestClient, session: Session, conversation_id: str) -> UUID:
    """An UNMATCHED Ticket whose two providers selected different definitions."""
    for name in ("Laptop Request", "Software Request"):
        create_definition(client, name, [])
    ticket_id = create_ticket(session, conversation_id)
    status = triage(session, ticket_id, {"Laptop Request": "0.95"}, {"Software Request": "0.90"})
    assert status == TicketStatus.UNMATCHED
    return ticket_id

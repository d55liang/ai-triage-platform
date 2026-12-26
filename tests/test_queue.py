"""Receiving and deleting messages, and the intake-events queues, against ElasticMQ."""

from collections.abc import Iterator

import pytest

from app.queue import TRIAGE_QUEUE_URL, delete_message, receive_message, sqs_client
from app.services.conversation_service import TURN_LEASE

pytestmark = pytest.mark.usefixtures("empty_queues")


def count_messages(queue_url: str) -> int:
    """Visible and in-flight messages, so a received but undeleted message still counts."""
    attributes = sqs_client.get_queue_attributes(
        QueueUrl=queue_url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return sum(int(value) for value in attributes.values())


def test_receive_returns_the_message() -> None:
    sqs_client.send_message(QueueUrl=TRIAGE_QUEUE_URL, MessageBody='{"a": 1}')

    message = receive_message(TRIAGE_QUEUE_URL, wait_seconds=1)

    assert message is not None
    assert message.body == '{"a": 1}'
    assert message.receipt_handle


def test_receive_from_empty_queue_returns_none() -> None:
    assert receive_message(TRIAGE_QUEUE_URL, wait_seconds=1) is None


def test_deleted_message_is_gone() -> None:
    sqs_client.send_message(QueueUrl=TRIAGE_QUEUE_URL, MessageBody='{"a": 1}')
    message = receive_message(TRIAGE_QUEUE_URL, wait_seconds=1)
    assert message is not None
    assert count_messages(TRIAGE_QUEUE_URL) == 1

    delete_message(TRIAGE_QUEUE_URL, message.receipt_handle)

    assert count_messages(TRIAGE_QUEUE_URL) == 0


@pytest.fixture
def intake_urls() -> Iterator[tuple[str, str]]:
    """intake-events and its DLQ, empty. Looked up by name: no app code uses these queues yet."""
    names = ("intake-events", "intake-events-dlq")
    queue_url, dlq_url = (sqs_client.get_queue_url(QueueName=name)["QueueUrl"] for name in names)
    for url in (queue_url, dlq_url):
        sqs_client.purge_queue(QueueUrl=url)
    yield queue_url, dlq_url
    for url in (queue_url, dlq_url):
        sqs_client.purge_queue(QueueUrl=url)


def test_intake_event_stays_hidden_longer_than_a_turn(intake_urls: tuple[str, str]) -> None:
    queue_url, _ = intake_urls
    attributes = sqs_client.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["VisibilityTimeout"]
    )["Attributes"]

    assert int(attributes["VisibilityTimeout"]) == 150
    assert TURN_LEASE.total_seconds() < int(attributes["VisibilityTimeout"])


def test_intake_event_moves_to_its_dlq_after_three_receives(intake_urls: tuple[str, str]) -> None:
    queue_url, dlq_url = intake_urls
    sqs_client.send_message(QueueUrl=queue_url, MessageBody='{"a": 1}')

    for _ in range(3):
        message = receive_message(queue_url, wait_seconds=1)
        assert message is not None
        # Ends the visibility timeout now, as if the worker had failed 150 s ago.
        sqs_client.change_message_visibility(
            QueueUrl=queue_url, ReceiptHandle=message.receipt_handle, VisibilityTimeout=0
        )

    assert receive_message(queue_url, wait_seconds=1) is None
    dead_letter = receive_message(dlq_url, wait_seconds=1)
    assert dead_letter is not None
    assert dead_letter.body == '{"a": 1}'

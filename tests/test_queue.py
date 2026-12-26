"""Receiving and deleting messages, and the intake-events queues, against ElasticMQ."""

import pytest

from app.queue import (
    INTAKE_EVENTS_QUEUE_URL,
    TRIAGE_QUEUE_URL,
    delete_message,
    receive_message,
    sqs_client,
)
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


def test_intake_event_stays_hidden_longer_than_a_turn() -> None:
    attributes = sqs_client.get_queue_attributes(
        QueueUrl=INTAKE_EVENTS_QUEUE_URL, AttributeNames=["VisibilityTimeout"]
    )["Attributes"]

    assert int(attributes["VisibilityTimeout"]) == 150
    assert TURN_LEASE.total_seconds() < int(attributes["VisibilityTimeout"])


def test_intake_event_moves_to_its_dlq_after_three_receives() -> None:
    # By name: no app code reads this queue.
    dlq_url = sqs_client.get_queue_url(QueueName="intake-events-dlq")["QueueUrl"]
    sqs_client.send_message(QueueUrl=INTAKE_EVENTS_QUEUE_URL, MessageBody='{"a": 1}')

    for _ in range(3):
        message = receive_message(INTAKE_EVENTS_QUEUE_URL, wait_seconds=1)
        assert message is not None
        # Ends the visibility timeout now, as if the worker had failed 150 s ago.
        sqs_client.change_message_visibility(
            QueueUrl=INTAKE_EVENTS_QUEUE_URL,
            ReceiptHandle=message.receipt_handle,
            VisibilityTimeout=0,
        )

    assert receive_message(INTAKE_EVENTS_QUEUE_URL, wait_seconds=1) is None
    dead_letter = receive_message(dlq_url, wait_seconds=1)
    assert dead_letter is not None
    assert dead_letter.body == '{"a": 1}'

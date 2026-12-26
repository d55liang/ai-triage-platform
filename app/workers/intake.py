"""Intake worker: lets the Intake Agent speak first about each Ticket that Triage finished.

Run with `python -m app.workers.intake`.
"""

import logging
import os
import signal
import time
from types import FrameType

from anthropic import Anthropic

from app.database import SessionLocal, Transaction
from app.dependencies import get_anthropic_client
from app.models.orm import Message
from app.models.queue import IntakeEventMessage
from app.queue import INTAKE_EVENTS_QUEUE_URL, delete_message, receive_message
from app.services.conversation_service import TurnInProgressError
from app.services.intake_service import run_event_turn

# With about 100 s of Turn after it, this fits in the queue's 150 s visibility timeout.
LEASE_WAIT_SECONDS = 25
LEASE_RETRY_SECONDS = 1

logger = logging.getLogger(__name__)


def _run_when_free(
    client: Anthropic, transaction: Transaction, event: IntakeEventMessage
) -> Message | None:
    """Runs the event's Turn, waiting for a Turn already in progress to end.

    Losing the lease is common: Triage can finish while the Turn that created the Ticket is still
    replying. Leaving that to SQS would cost the User 150 s and the message one of its receives.
    """
    deadline = time.monotonic() + LEASE_WAIT_SECONDS
    while True:
        try:
            return run_event_turn(client, transaction, event)
        except TurnInProgressError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(LEASE_RETRY_SECONDS)


def handle_event(body: str, client: Anthropic, transaction: Transaction) -> None:
    """Runs one message's Turn. Returning means delete the message; raising means keep it.

    A kept message comes back after the visibility timeout, and after three receives it moves to
    intake-events-dlq.
    """
    event = IntakeEventMessage.model_validate_json(body)
    reply = _run_when_free(client, transaction, event)
    outcome = "is stale" if reply is None else "is answered"
    logger.info(f"{event.event_type} for Ticket {event.payload.ticket_id} {outcome}")


def run() -> None:
    # Raises at startup for a missing key. The SDK's client accepts one until its first call, and
    # then every event would fail its way into a DLQ that nothing reads.
    os.environ["ANTHROPIC_API_KEY"]
    client = get_anthropic_client()
    stopping = False

    def stop(signum: int, frame: FrameType | None) -> None:
        # Finish the current message, so a Turn is never cut off between its tools and its reply.
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    while not stopping:
        try:
            # Long polling, with no transaction open while it waits.
            message = receive_message(INTAKE_EVENTS_QUEUE_URL)
            if message is None:
                continue
            handle_event(message.body, client, SessionLocal.begin)
            # Only after the reply committed. If this delete fails, the redelivery finds the event
            # answered and is deleted then.
            delete_message(INTAKE_EVENTS_QUEUE_URL, message.receipt_handle)
        except Exception:
            # The worker must outlive a failed Turn or an outage; the message is redelivered.
            logger.exception("Handling an intake event failed; it will be redelivered")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    run()

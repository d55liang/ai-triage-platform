from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.database import engine

# The migration just before Tickets move into Conversations.
BEFORE_TICKETS_MOVE = "b3f1c2a47d10"
# The migration just before the outbox accepts events about finished Tickets.
BEFORE_INTAKE_EVENTS = "c84e5d91a6f2"
USERS = ["migration-user-1", "migration-user-2"]


def test_downgrade_and_upgrade_round_trip(alembic_config: Config) -> None:
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")


def test_moving_tickets_into_conversations_keeps_their_data(alembic_config: Config) -> None:
    """The round trip above only covers empty tables. These rows are committed, so they're removed
    here; raw SQL, because the models only match the latest schema."""
    # Two Tickets for the first User, one for the second.
    owners = [USERS[0], USERS[0], USERS[1]]
    tickets = {uuid4(): (user_id, f"request {i}") for i, user_id in enumerate(owners)}
    users = {"users": USERS}
    try:
        command.downgrade(alembic_config, BEFORE_TICKETS_MOVE)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO tickets (ticket_id, user_id, message, status)"
                    " VALUES (:ticket_id, :user_id, :message, 'QUEUED')"
                ),
                [
                    {"ticket_id": ticket_id, "user_id": user_id, "message": message}
                    for ticket_id, (user_id, message) in tickets.items()
                ],
            )

        # Twice, because a downgrade keeps the Conversations: upgrading again must reuse them.
        for _ in range(2):
            command.upgrade(alembic_config, "head")
            with engine.connect() as connection:
                moved = connection.execute(
                    text(
                        "SELECT ticket_id, user_id, request"
                        " FROM tickets JOIN conversations USING (conversation_id)"
                        " WHERE user_id = ANY(:users)"
                    ),
                    users,
                ).all()
                owners_found = connection.scalars(
                    text("SELECT user_id FROM conversations WHERE user_id = ANY(:users)"), users
                ).all()
            assert {row.ticket_id: (row.user_id, row.request) for row in moved} == tickets
            assert sorted(owners_found) == USERS

            command.downgrade(alembic_config, BEFORE_TICKETS_MOVE)
            with engine.connect() as connection:
                restored = connection.execute(
                    text(
                        "SELECT ticket_id, user_id, message FROM tickets"
                        " WHERE user_id = ANY(:users)"
                    ),
                    users,
                ).all()
            assert {row.ticket_id: (row.user_id, row.message) for row in restored} == tickets
    finally:
        command.upgrade(alembic_config, "head")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "DELETE FROM tickets USING conversations"
                    " WHERE tickets.conversation_id = conversations.conversation_id"
                    " AND user_id = ANY(:users)"
                ),
                users,
            )
            connection.execute(text("DELETE FROM conversations WHERE user_id = ANY(:users)"), users)


def test_downgrade_removes_events_the_old_constraint_forbids(alembic_config: Config) -> None:
    """Committed rows again, so they're removed here."""
    events = {
        event_type: uuid4()
        for event_type in ("ticket.queued", "ticket.triaged", "ticket.unmatched", "ticket.failed")
    }
    ids = {"ids": list(events.values())}
    remaining = text("SELECT event_type FROM outbox_events WHERE event_id = ANY(:ids)")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO outbox_events (event_id, event_type, payload)"
                    " VALUES (:event_id, :event_type, '{}')"
                ),
                [{"event_id": i, "event_type": t} for t, i in events.items()],
            )

        command.downgrade(alembic_config, BEFORE_INTAKE_EVENTS)

        with engine.connect() as connection:
            assert connection.scalars(remaining, ids).all() == ["ticket.queued"]
    finally:
        command.upgrade(alembic_config, "head")
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM outbox_events WHERE event_id = ANY(:ids)"), ids)

"""add finished ticket event types

Revision ID: d7a4c61e9b35
Revises: c84e5d91a6f2
Create Date: 2026-12-25 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd7a4c61e9b35'
down_revision: Union[str, Sequence[str], None] = 'c84e5d91a6f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Written by hand: autogenerate doesn't compare CHECK constraints.
    op.drop_constraint(op.f("ck_outbox_events_outbox_event_type"), "outbox_events", type_="check")
    op.create_check_constraint(op.f("ck_outbox_events_outbox_event_type"), "outbox_events", "event_type IN ('ticket.queued', 'ticket.triaged', 'ticket.unmatched', 'ticket.failed')")


def downgrade() -> None:
    """Downgrade schema."""
    # The old constraint can't be added while these rows exist, and older code can't load them.
    # Losing them costs only proactive Messages.
    op.execute("DELETE FROM outbox_events WHERE event_type IN ('ticket.triaged', 'ticket.unmatched', 'ticket.failed')")
    op.drop_constraint(op.f("ck_outbox_events_outbox_event_type"), "outbox_events", type_="check")
    op.create_check_constraint(op.f("ck_outbox_events_outbox_event_type"), "outbox_events", "event_type IN ('ticket.queued')")

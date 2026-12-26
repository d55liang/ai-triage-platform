"""move tickets into conversations

Revision ID: c84e5d91a6f2
Revises: b3f1c2a47d10
Create Date: 2026-12-24 23:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c84e5d91a6f2'
down_revision: Union[str, Sequence[str], None] = 'b3f1c2a47d10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Written by hand: autogenerate sees a rename as a drop and an add, which loses the data.
    op.alter_column('tickets', 'message', new_column_name='request')

    # Nullable until every existing Ticket has a Conversation.
    op.add_column('tickets', sa.Column('conversation_id', sa.Uuid(), nullable=True))
    # One Conversation per owner. A downgrade keeps Conversations, so a second upgrade reuses them.
    op.execute("""
        INSERT INTO conversations (conversation_id, user_id)
        SELECT gen_random_uuid(), user_id
        FROM (SELECT DISTINCT user_id FROM tickets) AS owners
        WHERE NOT EXISTS (
            SELECT 1 FROM conversations WHERE conversations.user_id = owners.user_id
        )
    """)
    op.execute("""
        UPDATE tickets SET conversation_id = conversations.conversation_id
        FROM conversations WHERE conversations.user_id = tickets.user_id
    """)
    op.alter_column('tickets', 'conversation_id', nullable=False)
    op.create_foreign_key(
        op.f('fk_tickets_conversation_id_conversations'),
        'tickets', 'conversations', ['conversation_id'], ['conversation_id'], ondelete='RESTRICT',
    )
    op.create_index(op.f('ix_tickets_conversation_id'), 'tickets', ['conversation_id'], unique=False)

    # The owner now lives on the Conversation only.
    op.drop_column('tickets', 'user_id')


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column('tickets', sa.Column('user_id', sa.String(), nullable=True))
    op.execute("""
        UPDATE tickets SET user_id = conversations.user_id
        FROM conversations WHERE conversations.conversation_id = tickets.conversation_id
    """)
    op.alter_column('tickets', 'user_id', nullable=False)

    op.drop_index(op.f('ix_tickets_conversation_id'), table_name='tickets')
    op.drop_constraint(op.f('fk_tickets_conversation_id_conversations'), 'tickets', type_='foreignkey')
    op.drop_column('tickets', 'conversation_id')

    op.alter_column('tickets', 'request', new_column_name='message')

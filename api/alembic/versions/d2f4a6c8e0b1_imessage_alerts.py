"""iMessage alerts: a handle and a channel per person, an outbox, the relay's check-in

Revision ID: d2f4a6c8e0b1
Revises: a8c2e4f6b1d9
Create Date: 2026-11-29 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd2f4a6c8e0b1'
down_revision: Union[str, Sequence[str], None] = 'a8c2e4f6b1d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('app_user', sa.Column('imessage_handle', sa.String(length=320), nullable=True))
    # Everyone who exists already hears by push, as they did before.
    op.add_column(
        'app_user',
        sa.Column('alert_channel', sa.String(length=10), nullable=False, server_default='push'),
    )
    op.create_check_constraint(
        'ck_app_user_alert_channel', 'app_user', "alert_channel IN ('push', 'imessage', 'both')"
    )

    op.create_table(
        'imessage_outbox',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('dedupe_key', sa.String(length=200), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=True),
        sa.Column('url', sa.Text(), nullable=True),
        sa.Column('urgent', sa.Boolean(), nullable=False),
        sa.Column('also_pushed', sa.Boolean(), nullable=False),
        sa.Column('task_id', sa.Uuid(), nullable=True),
        sa.Column('state', sa.String(length=10), nullable=False),
        sa.Column('queued_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('result', sa.Text(), nullable=True),
        sa.Column('pushed_instead_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['app_user.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['task_id'], ['task.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('dedupe_key'),
    )
    op.create_index('ix_imessage_outbox_user_id', 'imessage_outbox', ['user_id'])
    op.create_index('ix_imessage_outbox_state', 'imessage_outbox', ['state'])

    op.create_table(
        'imessage_relay_checkin',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.String(length=20), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('imessage_relay_checkin')
    op.drop_index('ix_imessage_outbox_state', table_name='imessage_outbox')
    op.drop_index('ix_imessage_outbox_user_id', table_name='imessage_outbox')
    op.drop_table('imessage_outbox')
    op.drop_constraint('ck_app_user_alert_channel', 'app_user', type_='check')
    op.drop_column('app_user', 'alert_channel')
    op.drop_column('app_user', 'imessage_handle')

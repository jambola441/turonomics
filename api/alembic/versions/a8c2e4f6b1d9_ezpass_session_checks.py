"""each look at whether Chrome is logged in to E-ZPass

Revision ID: a8c2e4f6b1d9
Revises: c3e5a7b9d1f2
Create Date: 2026-11-29 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a8c2e4f6b1d9'
down_revision: Union[str, Sequence[str], None] = 'c3e5a7b9d1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'ezpass_check',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('state', sa.String(length=8), nullable=False),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('obstacle', sa.String(length=30), nullable=True),
        sa.Column('relogin_pending', sa.Boolean(), nullable=False),
        sa.Column('extension_version', sa.String(length=20), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_ezpass_check_at', 'ezpass_check', ['at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_ezpass_check_at', table_name='ezpass_check')
    op.drop_table('ezpass_check')

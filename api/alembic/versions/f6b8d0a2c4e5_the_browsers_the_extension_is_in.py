"""the browsers the extension is in, and which one is active

Revision ID: f6b8d0a2c4e5
Revises: e3a5c7b9d1f4
Create Date: 2026-12-01 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6b8d0a2c4e5'
down_revision: Union[str, Sequence[str], None] = 'e3a5c7b9d1f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'extension_browser',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=80), nullable=True),
        sa.Column('version', sa.String(length=20), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('active', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    # At most one active browser, held by the database rather than by care.
    op.create_index(
        'ix_extension_browser_one_active',
        'extension_browser',
        ['active'],
        unique=True,
        postgresql_where=sa.text('active'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_extension_browser_one_active', table_name='extension_browser')
    op.drop_table('extension_browser')

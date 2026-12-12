"""ticket evidence photos, and the Turo reimbursement a ticket was filed in

Revision ID: b2d4f6a8c0e1
Revises: a7c9e1b3d5f6
Create Date: 2026-12-12 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b2d4f6a8c0e1'
down_revision: Union[str, Sequence[str], None] = 'a7c9e1b3d5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('ticket', sa.Column('turo_reimbursement_id', sa.String(length=40), nullable=True))
    op.create_table(
        'ticket_evidence',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('filename', sa.String(length=200), nullable=False),
        sa.Column('content_type', sa.String(length=40), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('added_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['ticket_id'], ['ticket.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('ticket_id', 'sha256', name='uq_ticket_evidence_photo'),
    )
    op.create_index(op.f('ix_ticket_evidence_ticket_id'), 'ticket_evidence', ['ticket_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_ticket_evidence_ticket_id'), table_name='ticket_evidence')
    op.drop_table('ticket_evidence')
    op.drop_column('ticket', 'turo_reimbursement_id')

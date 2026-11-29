"""tasks for people: a clean kind, whose device a subscription is, a person without an email

Revision ID: c3e5a7b9d1f2
Revises: b8d0f2a4c6e8
Create Date: 2026-11-29 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3e5a7b9d1f2'
down_revision: Union[str, Sequence[str], None] = 'b8d0f2a4c6e8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Postgres will not let a new enum value be used in the transaction that
    # added it, and Alembic runs every pending migration in one. Committed on
    # its own, so a later migration in the same run can already write 'clean'.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE task_kind ADD VALUE IF NOT EXISTS 'clean'")

    # Null is the operator's device, which is what every existing row is.
    op.add_column('push_subscription', sa.Column('user_id', sa.Uuid(), nullable=True))
    op.create_foreign_key(
        'fk_push_subscription_user_id', 'push_subscription', 'app_user',
        ['user_id'], ['id'], ondelete='CASCADE',
    )
    op.create_index('ix_push_subscription_user_id', 'push_subscription', ['user_id'])

    # A contractor is a name to assign to; nothing needs their address.
    op.alter_column('app_user', 'email', existing_type=sa.String(length=320), nullable=True)


def downgrade() -> None:
    """Downgrade schema."""
    # The column was NOT NULL and unique; a person added without an email gets
    # one that is neither real nor shared, so the constraint can come back.
    op.execute(
        "UPDATE app_user SET email = 'person-' || id::text || '@invalid' WHERE email IS NULL"
    )
    op.alter_column('app_user', 'email', existing_type=sa.String(length=320), nullable=False)

    op.drop_index('ix_push_subscription_user_id', table_name='push_subscription')
    op.drop_constraint('fk_push_subscription_user_id', 'push_subscription', type_='foreignkey')
    op.drop_column('push_subscription', 'user_id')

    # Postgres cannot drop one value from an enum. Tasks of the kind are
    # retired so nothing reads a value the older code does not know, and the
    # value itself stays, unused; the upgrade's IF NOT EXISTS expects that.
    op.execute("UPDATE task SET state = 'cancelled', kind = 'maintenance' WHERE kind = 'clean'")

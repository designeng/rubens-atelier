"""schedules that fire on new mail

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-25 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0020'
down_revision: Union[str, Sequence[str], None] = '0019'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('schedules') as batch:
        batch.add_column(sa.Column('on_mail', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch.add_column(sa.Column('mail_cursor', sa.String(length=40), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('schedules') as batch:
        batch.drop_column('mail_cursor')
        batch.drop_column('on_mail')

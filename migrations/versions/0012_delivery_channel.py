"""webhook_deliveries.channel, recipient: the outbox serves notification channels too

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-24 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0012'
down_revision: Union[str, Sequence[str], None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('webhook_deliveries', schema=None) as batch_op:
        batch_op.add_column(sa.Column('channel', sa.String(length=40), nullable=False, server_default='webhook'))
        batch_op.add_column(sa.Column('recipient', sa.String(length=200), nullable=False, server_default=''))


def downgrade() -> None:
    """Downgrade schema."""
    # The old code would send every row to the webhook.
    op.execute("DELETE FROM webhook_deliveries WHERE channel <> 'webhook'")
    with op.batch_alter_table('webhook_deliveries', schema=None) as batch_op:
        batch_op.drop_column('recipient')
        batch_op.drop_column('channel')

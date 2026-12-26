"""what employees read, and what an action may be based on

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-26 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0023'
down_revision: Union[str, Sequence[str], None] = '0022'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'employee_reads',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('employee_id', sa.String(length=32), nullable=False),
        sa.Column('item_id', sa.String(length=32), nullable=True),
        sa.Column('conversation_id', sa.String(length=32), nullable=True),
        sa.Column('step', sa.Integer(), nullable=False),
        sa.Column('connector', sa.String(length=40), nullable=False),
        sa.Column('tool', sa.String(length=40), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('outside', sa.Boolean(), nullable=False),
        sa.Column('ref', sa.Text(), nullable=False),
        sa.Column('owner', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['employee_id'], ['employees.id']),
        sa.ForeignKeyConstraint(['item_id'], ['work_items.id']),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_employee_reads_item_id', 'employee_reads', ['item_id'])
    op.create_index('ix_employee_reads_conversation_id', 'employee_reads', ['conversation_id'])
    with op.batch_alter_table('employee_actions') as batch:
        batch.add_column(sa.Column('sources', sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('employee_actions') as batch:
        batch.drop_column('sources')
    op.drop_index('ix_employee_reads_conversation_id', table_name='employee_reads')
    op.drop_index('ix_employee_reads_item_id', table_name='employee_reads')
    op.drop_table('employee_reads')

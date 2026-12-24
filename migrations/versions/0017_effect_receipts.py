"""effect_receipts, which can only be added to

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-25 00:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0017'
down_revision: Union[str, Sequence[str], None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Actions carried out before this have no receipt: nobody recorded what they changed.
    op.create_table('effect_receipts',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('action_id', sa.String(length=32), nullable=False),
    sa.Column('digest', sa.String(length=64), nullable=False),
    sa.Column('source', sa.String(length=16), nullable=False),
    sa.Column('by', sa.String(length=200), nullable=True),
    sa.Column('ref', sa.Text(), nullable=True),
    sa.Column('version', sa.Text(), nullable=True),
    sa.Column('exact', sa.Boolean(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['action_id'], ['employee_actions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('action_id', 'source')
    )
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE FUNCTION effect_receipts_keep() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'effect_receipts can only be added to'; END $$
        """)
        op.execute("""
            CREATE TRIGGER effect_receipts_keep BEFORE UPDATE OR DELETE ON effect_receipts
            FOR EACH ROW EXECUTE FUNCTION effect_receipts_keep()
        """)
    else:
        for event in ('UPDATE', 'DELETE'):
            op.execute(f"""
                CREATE TRIGGER effect_receipts_no_{event.lower()} BEFORE {event} ON effect_receipts
                BEGIN SELECT RAISE(ABORT, 'effect_receipts can only be added to'); END
            """)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('effect_receipts')  # and its triggers
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('DROP FUNCTION effect_receipts_keep()')

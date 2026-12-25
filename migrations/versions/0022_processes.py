"""processes of several employees: who a run was, and which process a schedule starts

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-26 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0022'
down_revision: Union[str, Sequence[str], None] = '0021'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('runs') as batch:
        batch.add_column(sa.Column('employee_id', sa.String(length=32), nullable=True))
        batch.create_foreign_key('fk_runs_employee_id_employees', 'employees', ['employee_id'], ['id'])
    with op.batch_alter_table('schedules') as batch:
        batch.add_column(sa.Column('workflow', sa.String(length=64), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('schedules') as batch:
        batch.drop_column('workflow')
    with op.batch_alter_table('runs') as batch:
        batch.drop_constraint('fk_runs_employee_id_employees', type_='foreignkey')
        batch.drop_column('employee_id')

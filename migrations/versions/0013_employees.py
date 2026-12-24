"""employees; projects.repo optional; work_items.employee_id, notes.employee_id

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-24 20:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('employees',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('project_id', sa.String(length=32), nullable=False),
    sa.Column('slug', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('role', sa.String(length=64), nullable=False),
    sa.Column('instructions', sa.Text(), nullable=False),
    sa.Column('connectors', sa.JSON(), nullable=False),
    sa.Column('model', sa.String(length=100), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('project_id', 'slug')
    )
    with op.batch_alter_table('projects', schema=None) as batch_op:
        batch_op.alter_column('repo', existing_type=sa.String(length=200), nullable=True)
    for table in ('work_items', 'notes'):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(sa.Column('employee_id', sa.String(length=32), nullable=True))
            batch_op.create_foreign_key(f'{table}_employee_id_fkey', 'employees', ['employee_id'], ['id'])
            batch_op.create_index(batch_op.f(f'ix_{table}_employee_id'), ['employee_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    # The old code would show an employee's own notes to every agent of the project.
    op.execute("DELETE FROM notes WHERE employee_id IS NOT NULL")
    for table in ('notes', 'work_items'):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_index(batch_op.f(f'ix_{table}_employee_id'))
            batch_op.drop_constraint(f'{table}_employee_id_fkey', type_='foreignkey')
            batch_op.drop_column('employee_id')
    op.execute("UPDATE projects SET repo = '' WHERE repo IS NULL")
    with op.batch_alter_table('projects', schema=None) as batch_op:
        batch_op.alter_column('repo', existing_type=sa.String(length=200), nullable=False)
    op.drop_table('employees')

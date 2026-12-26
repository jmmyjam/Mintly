"""add graded_manual_value

Revision ID: a4d8e2c6b1f9
Revises: f7c3a9e1b2d4
Create Date: 2026-12-26

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4d8e2c6b1f9'
down_revision: Union[str, Sequence[str], None] = 'f7c3a9e1b2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'graded_manual_value',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('card_id', sa.String(), nullable=False),
        sa.Column('grader', sa.String(), nullable=False),
        sa.Column('grade', sa.String(), nullable=False),
        sa.Column('value', sa.Float(), nullable=True),
        sa.Column('set_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_graded_manual_value_user_id'), 'graded_manual_value',
                    ['user_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_graded_manual_value_user_id'), table_name='graded_manual_value')
    op.drop_table('graded_manual_value')

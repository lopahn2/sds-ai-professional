"""Retire incidents from the UI without touching their records (2026-11-28).

Additive only: two nullable columns and a partial index for the visible list. Hidden rows stay readable by id and
keep feeding resolution memory, AutoRAG and audit; only the UI lists, counts and maps skip them.
"""
from alembic import op
import sqlalchemy as sa
revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('incidents', sa.Column('hidden_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('incidents', sa.Column('hidden_batch', sa.String(64), nullable=True))
    op.create_index('ix_incidents_visible_created', 'incidents', [sa.text('created_at DESC')],
                    postgresql_where=sa.text('hidden_at IS NULL'))


def downgrade():
    raise RuntimeError('hidden incidents must be restored with `python -m app.visibility unhide`; '
                       'destructive downgrade is disabled')

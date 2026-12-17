"""Approve-then-execute remediation plans and operator questions (2026-11-28).

Additive only: two new tables. The new incident status `awaiting_operator` is a string value; no column changes.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'remediation_plans',
        sa.Column('id', sa.BigInteger, primary_key=True),
        sa.Column('incident_id', sa.BigInteger, sa.ForeignKey('incidents.id', ondelete='CASCADE'), nullable=False, index=True),
        sa.Column('command_id', sa.BigInteger, sa.ForeignKey('operator_commands.id'), nullable=True),
        sa.Column('parent_id', sa.BigInteger, sa.ForeignKey('remediation_plans.id'), nullable=True),
        sa.Column('origin', sa.String(16), nullable=False),
        sa.Column('loop_index', sa.Integer, nullable=False, server_default='0'),
        sa.Column('status', sa.String(24), nullable=False, index=True),
        sa.Column('reason', sa.Text),
        sa.Column('summary_ko', sa.Text),
        sa.Column('steps', JSONB),
        sa.Column('envelope', JSONB),
        sa.Column('plan_sha256', sa.String(64)),
        sa.Column('cause_key', sa.String(64)),
        sa.Column('failure', JSONB),
        sa.Column('result', JSONB),
        sa.Column('approved_by', sa.String(128)),
        sa.Column('approved_at', sa.DateTime(timezone=True)),
        sa.Column('auto_approved', sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        'operator_questions',
        sa.Column('id', sa.BigInteger, primary_key=True),
        sa.Column('incident_id', sa.BigInteger, sa.ForeignKey('incidents.id', ondelete='CASCADE'), nullable=False, index=True),
        sa.Column('plan_id', sa.BigInteger, sa.ForeignKey('remediation_plans.id'), nullable=True),
        sa.Column('reason_code', sa.String(64), nullable=False),
        sa.Column('known_ko', JSONB),
        sa.Column('missing_ko', JSONB),
        sa.Column('question_ko', sa.Text, nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='open', index=True),
        sa.Column('answer', sa.Text),
        sa.Column('answered_by', sa.String(128)),
        sa.Column('answered_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    raise RuntimeError('remediation plans and questions are audit records; destructive downgrade is disabled')

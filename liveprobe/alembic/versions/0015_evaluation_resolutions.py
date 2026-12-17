"""Persist the receipts and grade windows for evaluation resolution records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "evaluation_resolutions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("run_id", sa.String(255), nullable=False),
        sa.Column("incident_id", sa.BigInteger(), sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("receipt_hash", sa.String(64), nullable=False),
        sa.Column("receipts", JSONB(), nullable=False),
        sa.Column("grader_windows", JSONB(), nullable=False),
        sa.Column("recorded_by", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("run_id", "receipt_hash", name="uq_evaluation_resolution_receipts"),
    )
    op.create_index("ix_evaluation_resolutions_incident_id", "evaluation_resolutions", ["incident_id"])


def downgrade():
    connection = op.get_bind()
    connection.execute(sa.text("LOCK TABLE evaluation_resolutions IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM evaluation_resolutions)")):
        raise RuntimeError("0015 cannot drop evaluation_resolutions while it contains records")
    op.drop_table("evaluation_resolutions")

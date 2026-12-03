"""Execute customer requests automatically."""

import sqlalchemy as sa
from alembic import op

revision = "c5e8f2a41d37"
down_revision = "a7d4e1c90b52"
branch_labels = None
depends_on = None

PENDING = (
    "(status = 'pending' AND resolved_by IS NULL "
    "AND resolved_at IS NULL AND result IS NULL) OR "
)


def upgrade():
    op.add_column("operation_requests", sa.Column("automation", sa.String(16)))
    op.add_column(
        "operation_requests", sa.Column("automation_note", sa.Text())
    )
    op.add_column("operation_requests", sa.Column("boot_id", sa.String(64)))
    op.add_column(
        "operation_requests",
        sa.Column("started_at", sa.DateTime(timezone=True)),
    )
    op.create_check_constraint(
        "operation_automation",
        "operation_requests",
        "automation IN ('running', 'failed')",
    )
    # A request completed by the system has no resolver.
    op.drop_constraint("operation_resolution", "operation_requests")
    op.create_check_constraint(
        "operation_resolution",
        "operation_requests",
        PENDING + "(status <> 'pending' "
        "AND resolved_at IS NOT NULL AND length(trim(result)) > 0 "
        "AND result IS NOT NULL)",
    )


def downgrade():
    op.execute(
        "UPDATE operation_requests SET resolved_by = requested_by "
        "WHERE status <> 'pending' AND resolved_by IS NULL"
    )
    op.drop_constraint("operation_resolution", "operation_requests")
    op.create_check_constraint(
        "operation_resolution",
        "operation_requests",
        PENDING + "(status <> 'pending' AND resolved_by IS NOT NULL "
        "AND resolved_at IS NOT NULL AND length(trim(result)) > 0 "
        "AND result IS NOT NULL)",
    )
    op.drop_constraint("operation_automation", "operation_requests")
    for name in ("started_at", "boot_id", "automation_note", "automation"):
        op.drop_column("operation_requests", name)

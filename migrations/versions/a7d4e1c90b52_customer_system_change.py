"""Let customers request a system change."""

import sqlalchemy as sa
from alembic import op

revision = "a7d4e1c90b52"
down_revision = "f1a6c3b7d920"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("operation_requests", sa.Column("target_os", sa.String(32)))
    op.drop_constraint("operation_kind", "operation_requests")
    op.create_check_constraint(
        "operation_kind",
        "operation_requests",
        "kind IN ('start', 'stop', 'restart', 'reinstall')",
    )
    op.create_check_constraint(
        "operation_target_os",
        "operation_requests",
        "(kind = 'reinstall') = (target_os IS NOT NULL)",
    )
    op.add_column("reinstalls", sa.Column("operation_id", sa.BigInteger()))
    op.create_foreign_key(
        "reinstalls_operation_id_fkey",
        "reinstalls",
        "operation_requests",
        ["operation_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_reinstalls_operation_id", "reinstalls", ["operation_id"]
    )


def downgrade():
    op.drop_column("reinstalls", "operation_id")
    op.drop_constraint("operation_target_os", "operation_requests")
    op.drop_constraint("operation_kind", "operation_requests")
    op.execute("DELETE FROM operation_requests WHERE kind = 'reinstall'")
    op.drop_column("operation_requests", "target_os")
    op.create_check_constraint(
        "operation_kind",
        "operation_requests",
        "kind IN ('start', 'stop', 'restart')",
    )

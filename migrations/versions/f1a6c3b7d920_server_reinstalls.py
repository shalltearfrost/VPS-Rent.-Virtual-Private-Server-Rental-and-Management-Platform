"""Reinstall servers over SSH."""

import sqlalchemy as sa
from alembic import op

revision = "f1a6c3b7d920"
down_revision = "ebc4d38098b1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "servers",
        sa.Column(
            "ssh_port", sa.Integer(), nullable=False, server_default="22"
        ),
    )
    op.add_column("servers", sa.Column("host_key", sa.Text()))
    op.add_column("servers", sa.Column("detected_os", sa.String(32)))
    op.create_check_constraint(
        "server_ssh_port", "servers", "ssh_port BETWEEN 1 AND 65535"
    )
    op.create_table(
        "reinstalls",
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("requested_by", sa.BigInteger(), nullable=False),
        sa.Column("target_os", sa.String(32), nullable=False),
        sa.Column("previous_state", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("boot_id", sa.String(64)),
        sa.Column("installing_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.Text()),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'preparing', 'installing', "
            "'succeeded', 'failed')",
            name="reinstall_status",
        ),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name="reinstall_finished",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["server_id"], ["servers.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_reinstalls_server_id", "reinstalls", ["server_id"])
    op.create_index(
        "ix_reinstalls_requested_by", "reinstalls", ["requested_by"]
    )
    op.create_index(
        "uq_active_reinstall",
        "reinstalls",
        ["server_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('queued', 'preparing', 'installing')"
        ),
    )


def downgrade():
    op.drop_table("reinstalls")
    op.drop_constraint("server_ssh_port", "servers")
    op.drop_column("servers", "detected_os")
    op.drop_column("servers", "host_key")
    op.drop_column("servers", "ssh_port")

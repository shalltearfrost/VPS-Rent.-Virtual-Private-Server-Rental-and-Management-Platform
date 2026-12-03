"""Allow different SSH ports on the same server address."""

from alembic import op

revision = "0ac47bf623d1"
down_revision = "a7d4e1c90b52"
branch_labels = None
depends_on = None


def upgrade():
    op.create_unique_constraint(
        "uq_server_ssh_endpoint", "servers", ["address", "ssh_port"]
    )
    op.drop_constraint("servers_address_key", "servers", type_="unique")


def downgrade():
    op.create_unique_constraint("servers_address_key", "servers", ["address"])
    op.drop_constraint("uq_server_ssh_endpoint", "servers", type_="unique")

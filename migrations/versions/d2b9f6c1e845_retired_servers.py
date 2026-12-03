"""Let operators remove servers that have a rental history."""

from alembic import op

revision = "d2b9f6c1e845"
down_revision = "c5e8f2a41d37"
branch_labels = None
depends_on = None


def replace_states(states: str) -> None:
    op.drop_constraint("server_state", "servers")
    op.create_check_constraint(
        "server_state", "servers", f"state IN ({states})"
    )


def upgrade():
    replace_states(
        "'available', 'assigned', 'suspended', 'preparing', 'retired'"
    )


def downgrade():
    op.execute(
        "UPDATE servers SET state = 'preparing' WHERE state = 'retired'"
    )
    replace_states("'available', 'assigned', 'suspended', 'preparing'")

"""Remember the tools seen since an MCP server opted into inheritance."""

import sqlalchemy as sa
from alembic import op

revision = "b1ce389ac6e2"
down_revision = "d7c4e9a2b613"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspace_mcp_servers",
        sa.Column("inherit_new_tools", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("workspace_mcp_servers", sa.Column("known_tools", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("workspace_mcp_servers", "known_tools")
    op.drop_column("workspace_mcp_servers", "inherit_new_tools")

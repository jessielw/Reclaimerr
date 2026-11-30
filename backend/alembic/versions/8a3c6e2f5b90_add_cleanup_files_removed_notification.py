"""Add the cleanup file removal notification setting."""

import sqlalchemy as sa
from alembic import op

revision = "8a3c6e2f5b90"
down_revision = "d6b4e9a2710c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "notification_settings",
        sa.Column(
            "cleanup_files_removed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade():
    with op.batch_alter_table("notification_settings") as batch:
        batch.drop_column("cleanup_files_removed")

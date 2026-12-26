"""Add a Leaving Soon collection membership setting."""

import sqlalchemy as sa
from alembic import op

revision = "b864cf247a13"
down_revision = "ca83a45dd28c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "general_settings",
        sa.Column(
            "leaving_soon_collection_membership",
            sa.String(32),
            nullable=False,
            server_default="all_candidates",
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("general_settings") as batch_op:
        batch_op.drop_column("leaving_soon_collection_membership")

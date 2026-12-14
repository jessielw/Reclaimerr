"""Snapshot the integration that submitted a deletion request."""

import sqlalchemy as sa
from alembic import op

revision = "af4183a6b592"
down_revision = "8a3c6e2f5b90"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "delete_requests", sa.Column("submitted_by_api_token_id", sa.Integer())
    )
    op.add_column(
        "delete_requests", sa.Column("submitted_by_api_token_name", sa.String(100))
    )


def downgrade():
    op.drop_column("delete_requests", "submitted_by_api_token_name")
    op.drop_column("delete_requests", "submitted_by_api_token_id")

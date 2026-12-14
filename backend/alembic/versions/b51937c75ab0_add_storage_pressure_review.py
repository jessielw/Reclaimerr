"""Persist the current disk-pressure review selection."""

import sqlalchemy as sa
from alembic import op

revision = "b51937c75ab0"
down_revision = "af4183a6b592"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("general_settings", sa.Column("storage_pressure_review", sa.JSON()))


def downgrade():
    op.drop_column("general_settings", "storage_pressure_review")
